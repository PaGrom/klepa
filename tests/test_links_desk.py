"""links_look (#737): the turn waits for what the page is; what is refused, how long it may take, and what is kept."""

import asyncio
import logging

import pytest

from helpers import MEMBER, wait_until
from klepa_core.events import EventLog
from klepa_core.host.tools import ToolRefused
from klepa_core.links import desk as module
from klepa_core.links.desk import ASK, ONE_TIME, SAVING, LinkDesk, Said, forget_old
from klepa_core.links.look import Look

A, B = "https://example.org/a", "https://example.com/b"
NOW = 1_800_000_000.0


class Stand:
    def __init__(self, conn):
        self.conn, self.now = conn, NOW
        self.links, self.paused, self.having = [A, B], False, {"member"}
        self.looked, self.gate, self.ending = [], None, "ok"
        self.taken, self.gives = [], ("ok", "words of the reader")  # what the reader got, and what it answers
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

    async def read(self, look_id, person_id, seen, question, until):  # LinkReader.read
        self.taken.append((look_id, person_id, seen.title, question, until))
        assert dict(self.rows("id", "ending"))[look_id] is None
        if isinstance(self.gives, Exception):
            raise self.gives
        return self.gives

    def message(self, number=1):
        self.conn.execute(
            "INSERT OR IGNORE INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
            "VALUES (?, 'text', ?, ?, ?, 1, 1)",
            (number, MEMBER, number, MEMBER),
        )
        return number

    async def ask(self, link=1, question=None, message=1, run="run-1"):
        args = {"link": link} | ({} if question is None else {"question": question})
        return await self.desk.ask("member", MEMBER, self.message(message), run, args)

    async def refused(self, *args, **more):
        with pytest.raises(ToolRefused) as refusal:
            await self.ask(*args, **more)
        assert "example" not in str(refusal.value)
        return refusal.value.reason

    def rows(self, *columns):
        found = self.conn.execute(f"SELECT {', '.join(columns)} FROM link_look ORDER BY id").fetchall()
        return [tuple(row) if len(columns) > 1 else row[0] for row in found]


@pytest.fixture
def stand(core_db):
    return Stand(core_db[1])


OF = "Link {} of {}; a bare name beside a full address is not counted."
WORDS = "example.org says: words of the reader"
FOUND = Said(f"{OF.format(1, 2)} {SAVING}", WORDS)


def unseen(words, link=1, of=2):
    return Said(f"{OF.format(link, of)} {words} {ASK}")


async def test_the_turn_gets_what_the_page_is(stand):
    assert await stand.ask(2, "how much") == Said(f"{OF.format(2, 2)} {SAVING}", WORDS)
    assert stand.looked == [(B, "how much")]
    assert stand.taken == [(1, "member", "A title", "how much", NOW + 15)]
    columns = ("person_id", "chat_id", "host_message_id", "link", "address", "question", "ended_at", "ending")
    assert stand.rows(*columns) == [("member", MEMBER, 1, 2, B, None, NOW, "ok")]


@pytest.mark.parametrize(
    ("ending", "words"),
    [
        ("nothing", "Nothing can be seen there without a sign-in, or nothing that says what it is."),
        ("shut", "The site did not let Klepa in: it opens this page to no program, or only to who is signed in."),
        ("gone", "The site says that there is no page at this address, or none any more."),
        ("unreachable", "The page did not open: no answer came that Klepa can read."),
        ("refused", "The page did not open."),
        ("file", "There is a file at this address, not a page: Klepa does not open these."),
        ("one_time", ONE_TIME),
    ],
)
async def test_a_page_that_did_not_open_is_said_and_not_read(stand, ending, words):
    stand.links, stand.ending = ["https://www.example.org/a"], ending
    assert await stand.ask() == unseen(words, of=1)
    assert (stand.taken, stand.rows("ending")) == ([], [ending])


@pytest.mark.parametrize(
    ("ending", "words"),
    [
        ("nothing", "Nothing can be seen there without a sign-in, or nothing that says what it is."),
        ("busy", "There was no time to look at the page."),
        ("paused", "Klepa does not look at links now."),
        ("off", "Klepa does not look at links now."),
    ],
)
async def test_a_page_that_could_not_be_read(stand, ending, words):
    """Core's words name no site: a forwarded link's name is a stranger's words, and nothing would count them."""
    stand.gives = (ending, "")
    assert await stand.ask(2) == unseen(words, 2)
    assert stand.rows("ending") == [ending]


@pytest.mark.parametrize("where", ["look", "read"])
async def test_what_breaks_is_said_without_its_words(stand, caplog, where):
    caplog.set_level(logging.DEBUG)
    if where == "look":
        stand.ending = ValueError(f"no such {A}")
    else:
        stand.gives = ValueError(f"no such {A}")
    assert await stand.ask() == unseen("Klepa could not look at the page.")
    assert stand.rows("ending") == ["failed"]
    assert "example" not in caplog.text


async def test_an_address_is_kept_without_the_marks_of_a_share(stand):
    stand.links = [A + "?utm_source=x"]
    await stand.ask()
    assert stand.rows("address") == [A]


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
async def test_what_is_refused_leaves_nothing_behind(stand, caplog, links, link, question, reason):
    caplog.set_level(logging.DEBUG)
    stand.links = links
    assert await stand.refused(link, question) == reason
    assert (stand.rows("id"), stand.looked) == ([], [])
    assert "example" not in caplog.text
    assert not stand.conn.execute("SELECT 1 FROM event_log WHERE data LIKE '%example%'").fetchall()


async def test_a_number_too_high_hears_how_they_are_counted(stand):
    stand.links = [A]
    with pytest.raises(ToolRefused, match=r"no link 2: Core knows of 1; a bare name beside a full address is not"):
        await stand.ask(2)


async def test_a_question_of_200_characters_is_taken(stand):
    assert await stand.ask(1, "x" * 200) == FOUND


async def test_thirty_in_a_day(stand):
    stand.now = NOW - 3 * 86_400
    await stand.ask(message=100, run="old")
    stand.now = NOW - 86_399
    for number in range(1, 31):
        assert await stand.ask(message=number, run=f"run-{number}") == FOUND
    assert await stand.refused(message=31, run="run-31") == "link day"
    assert await stand.ask(message=5, run="again") == FOUND  # its row counts once
    stand.now = NOW + 86_400
    assert await stand.ask(message=31, run="run-31") == FOUND


async def test_a_link_is_looked_at_once_in_a_turn_and_again_when_the_turn_runs_anew(stand):
    await stand.ask()
    assert await stand.refused(question="and how much?") == "link again"
    assert len(stand.looked) == 1
    stand.now += 5  # OpenClaw tries a turn again under the same run id: the run here is the attempt's
    stand.ending = "unreachable"
    await stand.ask(run="run-2")
    assert len(stand.looked) == 2
    assert stand.rows("id", "created_at", "ended_at", "ending") == [(1, NOW + 5, NOW + 5, "unreachable")]


async def test_two_calls_for_one_link_at_the_same_time(stand):
    stand.gate = asyncio.Event()
    first = asyncio.create_task(stand.ask())
    await wait_until(lambda: stand.looked)
    assert await stand.refused() == "link again"
    stand.gate.set()
    assert await first == FOUND


async def test_the_looks_of_a_turn_are_remembered_not_for_ever(stand, monkeypatch):
    monkeypatch.setattr(module, "RUNS_KEPT", 2)
    for number in (1, 2, 3):
        await stand.ask(run=f"run-{number}", message=number)
    assert list(stand.desk._runs) == ["run-2", "run-3"]


# --- the time ---


async def test_one_page_is_opened_at_a_time(stand):
    stand.gate = asyncio.Event()
    asks = [asyncio.create_task(stand.ask(1)), asyncio.create_task(stand.ask(2))]
    await wait_until(lambda: stand.looked)
    await asyncio.sleep(0.02)
    assert stand.looked == [(A, None)]
    stand.gate.set()
    assert await asyncio.gather(*asks) == [FOUND, Said(f"{OF.format(2, 2)} {SAVING}", WORDS)]
    assert stand.looked == [(A, None), (B, None)]


async def test_the_time_is_one_for_all_looks_of_a_turn(stand):
    stand.links = [A, B, A + "/c"]
    await stand.ask(1)
    stand.now += 9
    await stand.ask(2)
    assert [taken[-1] for taken in stand.taken] == [NOW + 15, NOW + 15]
    stand.now += 6
    stand.gate = asyncio.Event()
    assert await stand.ask(3) == unseen("There was no time to look at the page.", 3, 3)
    stand.gate.set()
    await stand.ask(3, run="run-2", message=2)
    assert stand.taken[-1][-1] == NOW + 30


async def test_the_time_ends_an_opening_and_the_waiting_for_anothers(stand, monkeypatch):
    monkeypatch.setattr(module, "LOOK_SECONDS", 2)
    stand.gate = asyncio.Event()
    first = asyncio.create_task(stand.ask(1, run="run-1", message=1))
    await wait_until(lambda: stand.looked)
    monkeypatch.setattr(module, "LOOK_SECONDS", 0.05)  # over long before the first one's: on a busy Mac too
    said = [await stand.ask(2, run="run-2", message=2)]
    assert not first.done()
    assert len(stand.looked) == 1
    said.append(await asyncio.wait_for(first, 10))
    assert said == [unseen("There was no time to look at the page.", link) for link in (2, 1)]
    assert stand.rows("ending") == ["busy", "busy"]
    stand.gate = None
    assert await stand.ask(run="run-3") == FOUND  # the door is free again


@pytest.mark.parametrize("why", ["paused", "off"])
async def test_what_changed_while_it_waited_is_not_opened(stand, why):
    stand.gate = asyncio.Event()
    asks = [asyncio.create_task(stand.ask(link)) for link in (1, 2)]
    await wait_until(lambda: stand.looked)
    if why == "paused":
        stand.paused = True
    else:
        stand.having.clear()
    stand.gate.set()
    assert await asyncio.gather(*asks) == [FOUND, unseen("Klepa does not look at links now.", 2)]
    assert (len(stand.looked), stand.rows("ending")) == (1, ["ok", why])


async def test_a_turn_that_was_cut_ends_its_look(stand):
    stand.gate = asyncio.Event()
    ask = asyncio.create_task(stand.ask())
    await wait_until(lambda: stand.looked)
    ask.cancel()
    await asyncio.wait({ask})
    assert ask.cancelled()
    assert stand.rows("ending") == ["stopped"]


async def test_an_end_that_cannot_be_written_takes_nothing_from_the_answer(stand, caplog):
    stand.conn.execute(
        "CREATE TEMP TRIGGER locked BEFORE UPDATE OF ended_at ON link_look WHEN new.ended_at IS NOT NULL "
        "BEGIN SELECT RAISE(ABORT, 'locked'); END"
    )
    assert await stand.ask() == FOUND
    assert stand.rows("ending") == [None]
    assert "not written" in caplog.text


# --- how long it is kept ---


async def test_core_keeps_nothing_of_the_page_or_the_question(stand):
    await stand.ask(1, "MARKER question")
    everything = "\n".join(stand.conn.iterdump())
    assert "words of the" not in everything
    assert "MARKER" not in everything
    assert "words of" not in repr(FOUND)


async def test_the_start_ends_what_was_open_and_addresses_go_by_themselves(stand, monkeypatch):
    monkeypatch.setattr(module, "FORGET_EVERY", 0.02)
    await stand.ask()
    stand.conn.execute("UPDATE link_look SET ended_at = NULL, ending = NULL")  # Core was killed
    stand.now += 86_399
    for _ in range(2):  # the loop, started again after an error, ends no look that is on
        stop = asyncio.Event()
        task = asyncio.create_task(stand.desk.run(stop))
        await wait_until(lambda: stand.rows("ending") == ["stopped"])
        assert stand.rows("address") == [A]
        stop.set()
        await task
        stand.conn.execute("UPDATE link_look SET ending = 'stopped', ended_at = NULL")
    stand.now += 2
    stop = asyncio.Event()
    task = asyncio.create_task(stand.desk.run(stop))
    await wait_until(lambda: stand.rows("address") == [None])
    assert stand.rows("ended_at") == [None]
    stop.set()
    await task


async def test_after_a_month_the_rows_and_the_log_go(stand):
    day = 86_400
    for number, days in ((1, 31), (2, 29), (3, 0)):
        stand.now = NOW - days * day
        await stand.ask(message=number, run=str(number))
    log = "INSERT INTO event_log(at, kind, data) VALUES (?, ?, '{}')"
    for at in ("2026-12-15T08:00:00.000+00:00", "2026-12-17T08:00:00.000+00:00"):  # NOW is 2027-01-15, 08:00
        stand.conn.execute(log, (at, "link_look"))
        stand.conn.execute(log, (at, "job_launched"))
    forget_old(stand.conn, now=NOW)
    assert stand.rows("host_message_id", "address") == [(2, None), (3, A)]
    left = [tuple(row) for row in stand.conn.execute("SELECT substr(at, 1, 10), kind FROM event_log ORDER BY id")]
    assert left == [("2026-12-15", "job_launched"), ("2026-12-17", "link_look"), ("2026-12-17", "job_launched")]


def test_the_limits_are_the_designs():
    assert (module.DAY_LIMIT, module.QUESTION_CHARS, module.LOOK_SECONDS) == (30, 200, 15)
