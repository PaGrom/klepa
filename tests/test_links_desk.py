"""links_look and its lane (#737): what is taken and what is refused, one look at a time, and what is kept of it."""

import asyncio
import logging
import sqlite3

import pytest

from helpers import MEMBER, wait_until
from klepa_core.events import EventLog
from klepa_core.host.tools import ToolRefused
from klepa_core.links import desk as module
from klepa_core.links.desk import SAID, LinkDesk, forget_old
from klepa_core.links.look import Look

A, B = "https://example.org/a", "https://example.com/b"
NOW = 1_800_000_000.0


class Stand:
    def __init__(self, conn):
        self.conn, self.now = conn, NOW
        self.links, self.paused, self.having = [A, B], False, {"member"}
        self.looked, self.gate, self.ending = [], None, "ok"
        self.taken, self.reads = [], True  # what the reader got, and does it answer at once?
        self.desk = LinkDesk(
            conn,
            self,
            EventLog(conn),
            members={MEMBER: "member"},
            has=lambda person: person in self.having,
            paused=lambda: self.paused,
            forbidden={"Klepa.Example"},
            read=self.read,
            look=self.look,
            clock=lambda: self.now,
        )

    def of(self, person_id, telegram_id, chat_id, row_id):  # AskedLinks'
        assert (person_id, telegram_id, chat_id) == ("member", MEMBER, MEMBER)
        return self.links

    async def look(self, url, *, question, events, forbidden):
        self.looked.append((url, question))
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.ending, Exception):
            raise self.ending
        return Look(self.ending, "example.org", "A title", "words of the page", "")

    def read(self, look_id, person_id, asked_row, seen, question):  # LinkReader.take
        self.taken.append((look_id, person_id, asked_row, seen.title, question))
        if self.reads:
            self.desk.ended(look_id, "ok", "words of the reader")

    def message(self, number=1):
        self.conn.execute(
            "INSERT OR IGNORE INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
            "VALUES (?, 'text', ?, ?, ?, 1, 1)",
            (number, MEMBER, number, MEMBER),
        )
        return number

    def ask(self, link=1, question=None, message=1):
        args = {"link": link} | ({} if question is None else {"question": question})
        return self.desk.ask("member", MEMBER, self.message(message), args)

    def refused(self, *args, **more):
        with pytest.raises(ToolRefused) as refusal:
            self.ask(*args, **more)
        assert "example" not in str(refusal.value)
        return refusal.value.reason

    def rows(self, *columns):
        found = self.conn.execute(f"SELECT {', '.join(columns)} FROM link_look ORDER BY id").fetchall()
        return [tuple(row) if len(columns) > 1 else row[0] for row in found]


@pytest.fixture
def stand(core_db):
    return Stand(core_db[1])


@pytest.fixture
async def lane(stand):
    """The desk's loop, on."""
    stop = asyncio.Event()
    task = asyncio.create_task(stand.desk.run(stop))
    await asyncio.sleep(0)
    yield stop
    stop.set()
    await asyncio.wait_for(task, 1)


async def ended(stand, *endings):
    await wait_until(lambda: stand.rows("ending") == list(endings))


# --- what is taken ---


def test_a_link_is_taken_and_core_says_so_at_once(stand):
    assert stand.ask(2, "how much") == SAID
    assert SAID == (
        "Core is looking, and will tell the person itself. "
        "Say in one plain sentence what you did, nothing about the page."
    )
    assert stand.rows("person_id", "chat_id", "host_message_id", "link", "address", "question", "ended_at") == [
        ("member", MEMBER, 1, 2, B, "how much", None)
    ]


def test_an_address_is_kept_without_the_marks_of_a_share(stand):
    stand.links = [A + "?utm_source=x"]
    stand.ask()
    assert stand.rows("address", "question") == [(A, None)]


@pytest.mark.parametrize(
    ("links", "link", "question", "reason"),
    [
        ([A], 1, "x" * 201, "link question"),
        ([A], 0, None, "link number"),
        ([A], -1, None, "link number"),
        ([A], 4, None, "link number"),
        ([A], 2, None, "link number"),
        ([], 1, None, "link none"),
        (["https://192.168.1.1/example"], 1, None, "link refused"),
        (["ftp://example.org/a"], 1, None, "link refused"),
        (["https://klepa.example/a"], 1, None, "link refused"),
        (["https://KLEPA.example./a"], 1, None, "link refused"),
        (["https://example.org/reset-password?x=1"], 1, None, "link one time"),
    ],
)
def test_what_is_refused_leaves_nothing_behind(stand, caplog, links, link, question, reason):
    caplog.set_level(logging.DEBUG)
    stand.links = links
    assert stand.refused(link, question) == reason
    assert stand.rows("id") == []
    assert "example" not in caplog.text
    assert not stand.conn.execute("SELECT 1 FROM event_log WHERE data LIKE '%example%'").fetchall()


def test_a_question_of_200_characters_is_taken(stand):
    assert stand.ask(1, "x" * 200) == SAID


def test_thirty_in_a_day(stand):
    stand.now = NOW - 3 * 86_400
    stand.ask(message=100)
    stand.now = NOW - 86_399
    for number in range(1, 31):
        assert stand.ask(message=number) == SAID
    stand.now = NOW
    assert stand.refused(message=31) == "link day"
    assert stand.ask(message=5) == SAID  # asked before: no new look
    stand.now = NOW + 2
    assert stand.ask(message=31) == SAID


@pytest.mark.parametrize("ending", ["ok", "nothing", "file", "refused", "one_time", "unreachable"])
async def test_the_same_link_of_a_message_is_looked_at_once(stand, lane, ending):
    stand.ending = ending
    assert stand.ask() == stand.ask() == SAID
    await ended(stand, ending)
    stand.links = []  # a repeat does not need the message
    assert stand.ask() == SAID
    await asyncio.sleep(0.05)
    assert stand.looked == [(A, False)]


@pytest.mark.parametrize("ending", ["stopped", "failed", "busy", "paused", "off"])
def test_a_look_that_never_was_promises_nothing(stand, ending):
    stand.ask()
    stand.conn.execute("UPDATE link_look SET ending = ?, ended_at = 1", (ending,))
    assert stand.refused() == "link not looked"
    assert len(stand.rows("id")) == 1


# --- the lane ---


async def test_one_at_a_time_in_the_order_asked(stand, lane):
    stand.gate = asyncio.Event()
    stand.ask(1, "how much")
    stand.ask(2)
    await wait_until(lambda: stand.looked)
    await asyncio.sleep(0.05)
    assert stand.looked == [(A, True)]
    stand.gate.set()
    await ended(stand, "ok", "ok")
    assert stand.looked == [(A, True), (B, False)]
    assert stand.rows("question", "ended_at") == [(None, NOW), (None, NOW)]


async def test_what_was_open_when_core_stopped_is_not_looked_at_again(stand):
    stand.ask(1, "how much")
    stop = asyncio.Event()
    task = asyncio.create_task(stand.desk.run(stop))
    await ended(stand, "stopped")
    stop.set()
    await task
    assert stand.looked == []
    assert stand.rows("question") == [None]


@pytest.mark.parametrize("why", ["paused", "off", "busy"])
async def test_what_changed_meanwhile_is_not_opened(stand, lane, why):
    stand.gate = asyncio.Event()
    stand.ask(1)
    stand.ask(2)
    await wait_until(lambda: stand.looked)
    if why == "paused":
        stand.paused = True
    elif why == "off":
        stand.having.clear()
    else:
        stand.now += 61
    stand.gate.set()
    await ended(stand, "ok", why)
    assert len(stand.looked) == 1


async def test_a_look_that_breaks_does_not_stop_the_next(stand, lane, caplog):
    caplog.set_level(logging.DEBUG)
    stand.ending = ValueError(f"no such {A}")
    stand.ask(1)
    await ended(stand, "failed")
    stand.ending = "ok"
    stand.ask(2)
    await ended(stand, "failed", "ok")
    assert "example" not in caplog.text


async def test_a_stop_does_not_wait_for_a_look(stand):
    stop = asyncio.Event()
    stand.gate = asyncio.Event()
    task = asyncio.create_task(stand.desk.run(stop))
    await asyncio.sleep(0)
    stand.ask()
    await wait_until(lambda: stand.looked)
    stop.set()
    await asyncio.wait_for(task, 1)
    assert stand.rows("ending") == [None]  # the next start ends it


async def test_a_page_that_opened_is_read_and_its_row_stays_open(stand, lane):
    stand.reads = False
    stand.ask(1, "how much", message=5)
    stand.ask(2, message=5)
    await wait_until(lambda: len(stand.taken) == 2)  # the lane goes on meanwhile, and opens none twice
    assert stand.looked == [(A, True), (B, False)]
    assert stand.taken == [(1, "member", 5, "A title", "how much"), (2, "member", 5, "A title", None)]
    assert stand.rows("ending", "question") == [(None, "how much"), (None, None)]
    assert stand.ask(1, message=5) == SAID
    stand.desk.ended(1, "nothing", "")
    assert stand.rows("ending", "ended_at", "question") == [("nothing", NOW, None), (None, None, None)]
    stand.now += 5
    stand.desk.ended(1, "ok", "late")
    assert stand.rows("ending", "ended_at")[0] == ("nothing", NOW)


async def test_an_end_that_cannot_be_written_is_written_when_the_loop_starts_again(stand, monkeypatch):
    stand.ending, ended_, broken = "nothing", stand.desk.ended, [True]

    def ended(*end):
        if broken[0]:
            raise sqlite3.OperationalError("locked")
        ended_(*end)

    monkeypatch.setattr(stand.desk, "ended", ended)
    stop = asyncio.Event()
    task = asyncio.create_task(stand.desk.run(stop))
    await asyncio.sleep(0)
    stand.ask()
    with pytest.raises(sqlite3.OperationalError):
        await asyncio.wait_for(task, 2)
    broken[0] = False
    task = asyncio.create_task(stand.desk.run(stop))
    await wait_until(lambda: stand.rows("ending") == ["nothing"])
    assert len(stand.looked) == 1
    stop.set()
    await task


@pytest.mark.parametrize("ending", ["nothing", "file", "refused", "one_time", "unreachable"])
async def test_a_page_that_did_not_open_is_not_read(stand, lane, ending):
    stand.ending = ending
    stand.ask()
    await ended(stand, ending)
    assert stand.taken == []


async def test_a_lane_started_again_ends_and_opens_nothing_that_is_being_read(stand):
    """An error of the database starts the loop anew, with the same desk."""
    stand.reads = False
    for _ in range(2):
        stop = asyncio.Event()
        task = asyncio.create_task(stand.desk.run(stop))
        await asyncio.sleep(0)
        if not stand.taken:
            stand.ask()
        await wait_until(lambda: stand.taken)
        await asyncio.sleep(0.05)
        stop.set()
        await task
    assert len(stand.looked) == 1
    assert stand.rows("ending") == [None]


async def test_the_page_goes_nowhere_yet(stand, lane):
    stand.ask()
    await ended(stand, "ok")
    everything = [tuple(row) for row in stand.conn.execute("SELECT * FROM link_look")]
    everything += [tuple(row) for row in stand.conn.execute("SELECT * FROM event_log")]
    assert "words of the" not in repr(everything)


# --- how long it is kept ---


async def test_the_lane_forgets_addresses_by_itself(stand, monkeypatch):
    monkeypatch.setattr(module, "FORGET_EVERY", 0.02)
    stand.ask(1)
    stand.now += 86_399
    stop = asyncio.Event()
    task = asyncio.create_task(stand.desk.run(stop))
    await ended(stand, "stopped")
    assert stand.rows("address") == [A]
    stand.now += 2
    await wait_until(lambda: stand.rows("address") == [None])
    stop.set()
    await task


def test_after_a_month_the_rows_and_the_log_go(stand):
    day = 86_400
    for number, days in ((1, 31), (2, 29), (3, 0)):
        stand.now = NOW - days * day
        stand.ask(message=number)
    log = "INSERT INTO event_log(at, kind, data) VALUES (?, ?, '{}')"
    for at in ("2026-12-15T08:00:00.000+00:00", "2026-12-17T08:00:00.000+00:00"):  # NOW is 2027-01-15, 08:00
        stand.conn.execute(log, (at, "link_look"))
        stand.conn.execute(log, (at, "job_launched"))
    forget_old(stand.conn, now=NOW)
    assert stand.rows("host_message_id", "address") == [(2, None), (3, A)]
    left = [tuple(row) for row in stand.conn.execute("SELECT substr(at, 1, 10), kind FROM event_log ORDER BY id")]
    assert left == [("2026-12-15", "job_launched"), ("2026-12-17", "link_look"), ("2026-12-17", "job_launched")]


def test_the_limits_are_the_designs(stand):
    assert (module.DAY_LIMIT, module.QUESTION_CHARS, module.WAIT_SECONDS) == (30, 200, 60)
