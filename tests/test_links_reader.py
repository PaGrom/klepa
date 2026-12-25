"""The lane of the runs that read a page (#737): one at a time, after the turn that asked, in memory alone."""

import asyncio
import logging
import sqlite3

import pytest

from helpers import MEMBER, host_peers, reader_of, wait_until
from klepa_core.events import EventLog
from klepa_core.host.queue import HostQueue
from klepa_core.host.tools import ToolRefused
from klepa_core.host.turns import link_key
from klepa_core.links import reader as module
from klepa_core.links.look import Look
from klepa_core.links.reader import LinkReader
from klepa_core.links.sentence import page_text

NOW = 1_800_000_000.0
SEEN = Look("ok", "example.org", "MARKER title", "MARKER words of the page")


class Stand:
    def __init__(self, core_db):
        cfg, self.conn, journal = core_db
        self.now, self.boot, self.paused, self.up = NOW, "boot-2", False, True
        self.having, self.names = {"member"}, ["Quaxley"]
        self.launched, self.ends, self.deleted, self.tidied = [], [], [], 0
        self.launch_gives, self.delete_gives, self.left, self.all_gone = True, True, [], True
        self.queue = HostQueue(self.conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=lambda: self.now)
        self.reader = LinkReader(
            self.conn,
            self.queue,
            self.launch,
            self.delete,
            self.tidy,
            lambda: self.up,
            EventLog(self.conn),
            has=lambda person: person in self.having,
            paused=lambda: self.paused,
            boot=lambda: self.boot,
            names=lambda: self.names,
            ended=lambda *end: self.ends.append(end),
            clock=lambda: self.now,
        )
        self.queue.link_text = self.reader.text
        self.looked()

    def looked(self):
        """An earlier look, long ended: of no page here."""
        self.conn.execute(
            "INSERT INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
            "VALUES (999, 'text', 1, 999, 1, 1, 1)"
        )
        row = "INSERT INTO link_look(person_id, chat_id, host_message_id, link, created_at, ended_at)"
        self.conn.execute(f"{row} VALUES ('member', 1, 999, 1, 1, 1)")

    async def launch(self, message):
        # the job's hooks may come before the gateway's answer
        self.launched.append((message, self.queue.background_text(message), self.reader.is_turn(message)))
        if isinstance(self.launch_gives, Exception):
            raise self.launch_gives
        return self.launch_gives

    async def delete(self, key):
        self.deleted.append(key)
        return self.delete_gives

    async def tidy(self, mine):
        self.tidied += 1
        self.mine = mine
        return self.left, self.all_gone

    def turn(self, row, *, boot="boot-2", expires=600.0):
        """A person's message, and the run that answers it."""
        self.conn.execute(
            "INSERT INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
            "VALUES (?, 'text', ?, ?, ?, 1, 1)",
            (row, MEMBER, row, MEMBER),
        )
        self.conn.execute(
            "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, registered_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"run-{row}", boot, MEMBER, MEMBER, row, self.now, self.now + expires),
        )

    def over(self, row):
        self.conn.execute("UPDATE host_run SET ended_at = ? WHERE run_id = ?", (self.now, f"run-{row}"))

    def take(self, look=1, row=1, question=None, seen=SEEN):
        self.reader.take(look, "member", row, seen, question)

    async def steps(self, count=1):
        for _ in range(count):
            await self.reader.step()

    @property
    def job(self):
        return self.launched[-1][0]

    def refused(self, text, job=None):
        with pytest.raises(ToolRefused) as refusal:
            self.reader.say(self.job if job is None else job, text)
        return refusal.value


@pytest.fixture
def stand(core_db):
    return Stand(core_db)


async def test_with_no_look_ever_the_gateway_is_asked_nothing(stand):
    """An install where nobody has links: the lane runs there too."""
    stand.conn.execute("DELETE FROM link_look")
    stand.conn.execute("DELETE FROM host_message")
    await stand.steps(2)
    assert stand.tidied == 0
    stand.looked()  # the first one, and what an older Core left goes before its run
    stand.take()
    await stand.steps()
    assert (stand.tidied, len(stand.launched)) == (1, 1)


# --- when it starts ---


async def test_it_starts_once_the_turn_that_asked_is_over(stand):
    stand.turn(1)
    stand.take()
    await stand.steps(2)
    assert stand.launched == []
    stand.over(1)
    await stand.steps()
    [(message, text, known)] = stand.launched
    assert text == page_text(SEEN, None)
    assert known is True
    row = stand.conn.execute("SELECT kind, chat_id, sender_id FROM host_message WHERE id = ?", (message,)).fetchone()
    assert tuple(row) == ("reading", reader_of("personal:member"), reader_of("personal:member"))


async def test_a_run_of_an_earlier_boot_holds_nothing_up(stand):
    stand.turn(1, boot="boot-1")
    stand.take()
    await stand.steps()
    assert len(stand.launched) == 1


async def test_a_turn_that_is_run_again_is_waited_for_again(stand):
    stand.turn(1, boot="boot-1")
    stand.boot = None  # the gateway starts anew
    stand.take()
    await stand.steps()
    stand.boot = "boot-2"
    stand.conn.execute("UPDATE host_run SET boot_id = 'boot-2'")
    stand.now += 100
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [])
    stand.over(1)
    await stand.steps()
    assert len(stand.launched) == 1


async def test_one_long_turn_holds_nobody_elses_page(stand):
    stand.turn(1)
    stand.turn(2)
    stand.over(2)
    stand.take(1, 1)
    stand.take(2, 2, "is it white?")
    await stand.steps()
    assert [text for _, text, _ in stand.launched] == [page_text(SEEN, "is it white?")]


async def test_a_turn_that_never_ends_lets_its_page_go(stand):
    """Its registration runs out before the ten minutes are over: that is no end."""
    stand.turn(1, expires=540)
    stand.take()
    stand.now += 570
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [])
    stand.now += 31
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [(1, "busy", "")])


async def test_a_page_with_its_sites_name_alone_is_not_read(stand):
    stand.take(seen=Look("ok", "vk.com", "VK"))
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [(1, "nothing", "")])


@pytest.mark.parametrize(("what", "ending"), [("paused", "paused"), ("off", "off")])
async def test_what_is_looked_at_right_before(stand, what, ending):
    stand.turn(1)
    stand.take()
    await stand.steps()
    stand.over(1)
    if what == "paused":
        stand.paused = True
    else:
        stand.having.clear()
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [(1, ending, "")])


@pytest.mark.parametrize("missing", ["host", "boot", "names", "peer"])
async def test_what_is_missing_is_waited_for_a_minute(stand, missing):
    if missing == "host":
        stand.up = False
    elif missing == "boot":
        stand.boot = None
    elif missing == "names":  # not read yet, while the plugin may still put one in
        stand.names = None
    else:
        stand.queue.peers = type(stand.queue.peers)(b"key")
    stand.take()
    await stand.steps()
    stand.now += 59
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [])
    stand.now += 2
    await stand.steps()
    assert (stand.launched, stand.ends) == ([], [(1, "busy", "")])


@pytest.mark.parametrize("gives", [False, None, RuntimeError("MARKER")])
async def test_a_job_the_gateway_does_not_take(stand, gives):
    stand.launch_gives = gives
    stand.take(1)
    stand.take(2)
    await stand.steps()
    assert stand.ends == [(1, "busy", "")]
    stand.launch_gives = True
    await stand.steps()
    assert len(stand.launched) == 2


async def test_one_at_a_time(stand):
    stand.take(1)
    stand.take(2)
    await stand.steps(2)
    first = stand.job
    stand.reader.say(first, "A bookcase.")
    await stand.steps()
    assert len(stand.launched) == 1
    stand.reader.on_end(first, True)
    await stand.steps()
    assert len(stand.launched) == 2


# --- its text ---


async def test_its_text_is_checked_and_taken_once(stand):
    stand.take()
    await stand.steps()
    stand.reader.say(stand.job, "A white bookcase, dear Quaxley: https://a.example")
    assert stand.ends == [(1, "ok", "A white bookcase, dear \u2026: \u2026")]
    assert stand.refused("Another").reason == "link over"
    stand.reader.on_end(stand.job, True)
    assert len(stand.ends) == 1


async def test_a_name_that_the_page_has_stays(stand):
    stand.take(seen=Look("ok", "example.org", "A book by Quaxley"))
    await stand.steps()
    stand.reader.say(stand.job, "A book by Quaxley.")
    assert stand.ends == [(1, "ok", "A book by Quaxley.")]


@pytest.mark.parametrize("empty", ["", "  ", "https://a.example"])
async def test_an_empty_text_says_nothing(stand, empty):
    stand.take()
    await stand.steps()
    stand.reader.say(stand.job, empty)
    assert stand.ends == [(1, "nothing", "")]


@pytest.mark.parametrize(("question", "limit"), [(None, 200), ("is it white?", 600)])
async def test_a_text_too_long_may_be_given_again(stand, question, limit):
    stand.take(question=question)
    await stand.steps()
    for text in ("a" * (limit + 1), "a" * 100_000):
        refusal = stand.refused(text)
        assert refusal.reason == "link long"
        assert f"at most {limit} characters" in str(refusal)
    stand.reader.say(stand.job, "a" * limit)
    assert stand.ends == [(1, "ok", "a" * limit)]


# --- how it ends without one ---


@pytest.mark.parametrize(("ok", "ending"), [(True, "nothing"), (False, "busy")])
async def test_an_end_without_a_text(stand, ok, ending):
    stand.take(1)
    stand.take(2)
    await stand.steps()
    stand.reader.on_end(stand.job, ok)
    assert stand.ends == [(1, ending, "")]
    await stand.steps()
    assert len(stand.launched) == 2


@pytest.mark.parametrize("end", ["heard", "late", "text"])
@pytest.mark.parametrize("what", ["paused", "off"])
async def test_a_pause_and_an_entry_taken_away_during_the_run(stand, what, end):
    stand.take()
    await stand.steps()
    if what == "paused":
        stand.paused = True
    else:
        stand.having.clear()
    if end == "heard":
        stand.reader.on_end(stand.job, True)
    elif end == "late":
        stand.now += 61
        await stand.steps()
    else:
        assert stand.refused("A bookcase.").reason == "link over"
    assert stand.ends == [(1, what, "")]


async def test_a_minute_without_a_text(stand):
    stand.take(1)
    stand.take(2)
    await stand.steps()
    first = stand.job
    stand.now += 61
    assert stand.refused("Late.").reason == "link over"
    assert stand.ends == [(1, "busy", "")]
    await stand.steps()
    assert len(stand.launched) == 2  # its end never came
    assert stand.refused("Later yet.", first).reason == "link over"
    stand.reader.on_end(first, False)
    assert stand.reader.current == stand.job


async def test_a_job_nobody_knows(stand):
    assert stand.reader.is_turn(77) is False
    assert stand.refused("A bookcase.", 77).reason == "link over"
    stand.reader.on_end(77, True)
    assert stand.ends == []


# --- what is left of it ---


async def test_the_page_goes_with_its_end_and_the_session_after_it(stand):
    stand.take()
    await stand.steps()
    job = stand.job
    stand.reader.say(job, "A bookcase.")
    assert stand.queue.background_text(job) is None
    await stand.steps()
    assert stand.deleted == []  # the run is on
    assert stand.reader.is_turn(job) is True  # its end is still to be heard
    stand.reader.on_end(job, True)
    await stand.steps()
    assert stand.deleted == [link_key(job)]
    assert stand.reader.is_turn(job) is False
    row = stand.conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (job,)).fetchone()
    assert row[0] is not None  # retired


async def test_a_failed_delete_is_tried_again(stand):
    stand.delete_gives = False
    stand.take()
    await stand.steps()
    stand.reader.on_end(stand.job, True)
    await stand.steps(3)
    assert len(stand.deleted) == 1
    stand.now += 2.5
    await stand.steps(2)
    assert len(stand.deleted) == 2
    stand.delete_gives = True
    stand.now += 4.5
    await stand.steps(2)
    assert len(stand.deleted) == 3


async def test_a_session_whose_end_never_came_goes_too(stand):
    stand.take()
    await stand.steps()
    stand.now += 61
    await stand.steps()
    assert stand.deleted == [link_key(stand.job)]


async def test_what_an_earlier_core_left_goes_first_and_once(stand):
    row = stand.queue.add_link(reader_of("personal:member"))
    stand.left = [row]
    stand.take()
    await stand.steps(3)
    assert stand.tidied == 1
    assert len(stand.launched) == 1
    answered = stand.conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (row,)).fetchone()[0]
    assert answered is not None


async def test_what_cannot_go_is_tried_again_later_and_holds_no_page(stand):
    """OpenClaw refuses some deletes for good: else no page would ever be read again."""
    stand.all_gone = False
    stand.take()
    await stand.steps()
    assert (stand.tidied, len(stand.launched)) == (1, 1)
    assert stand.mine == set()
    for wait in (2, 4, 8):
        stand.now += wait - 1
        await stand.steps()
        before = stand.tidied
        stand.now += 1
        await stand.steps()
        assert stand.tidied == before + 1
    assert stand.mine == {link_key(stand.job)}  # the page being read now is none of an earlier Core's


async def test_a_job_the_gateway_may_have_taken_after_all_is_looked_for_later(stand):
    """The call timed out in Core, and the session is made after it: gone now would not say gone."""
    stand.launch_gives = None
    stand.take()
    await stand.steps(2)
    assert (stand.ends, stand.deleted) == ([(1, "busy", "")], [])
    stand.now += 61
    await stand.steps()
    assert stand.deleted == [link_key(stand.job)]


async def test_an_end_that_cannot_be_written_is_told_again(stand, monkeypatch):
    """The database was locked: else the row would stay open until Core starts anew."""
    broken = [True]

    def ended(*end):
        if broken[0]:
            raise sqlite3.OperationalError("locked")
        stand.ends.append(end)

    monkeypatch.setattr(stand.reader, "ended", ended)
    stand.take(1, seen=Look("ok", "vk.com", "VK"))
    with pytest.raises(sqlite3.OperationalError):
        await stand.steps()
    broken[0] = False
    await stand.steps()
    assert stand.ends == [(1, "nothing", "")]
    stand.take(2)
    await stand.steps()
    broken[0] = True
    with pytest.raises(sqlite3.OperationalError):
        stand.reader.on_end(stand.job, True)
    broken[0] = False
    stand.now += 61
    await stand.steps()
    assert stand.ends[1:] == [(2, "busy", "")]


async def test_the_loop_and_its_stop(stand):
    stop = asyncio.Event()
    run = asyncio.create_task(stand.reader.run(stop))
    await asyncio.sleep(0)
    stand.take()
    await wait_until(lambda: stand.launched, timeout=2)
    stop.set()
    await asyncio.wait_for(run, 1)
    assert stand.ends == []  # the next start of Core ends the row
    again = asyncio.create_task(stand.reader.run(stop := asyncio.Event()))
    await asyncio.sleep(0.05)
    assert (stand.tidied, stand.deleted) == (1, [])  # a loop started again deletes nothing of its own
    stop.set()
    await asyncio.wait_for(again, 1)


async def test_nothing_of_the_page_is_told(stand, caplog):
    caplog.set_level(logging.DEBUG)
    stand.take(1, question="MARKER question")
    await stand.steps()
    told = [str(stand.refused("MARKER " * 100))]
    stand.reader.say(stand.job, "MARKER")
    stand.reader.on_end(stand.job, True)
    stand.launch_gives = RuntimeError("MARKER")
    stand.take(2)
    await stand.steps()
    told += [record.getMessage() for record in caplog.records]
    told += [str(row[0]) for row in stand.conn.execute("SELECT data FROM event_log")]
    told += ["\n".join(stand.conn.iterdump()), repr(stand.reader.__dict__)]
    assert stand.ends[-1] == (2, "busy", "")
    for word in ("MARKER", "example.org"):
        assert not [line for line in told if word in line]


def test_how_long():
    assert (module.RUN_SECONDS, module.TURN_SECONDS) == (60.0, 600.0)
