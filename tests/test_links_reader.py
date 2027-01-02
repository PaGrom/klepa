"""The runs that read a page (#737): one at a time, beside the turn that waits for the text, in memory alone."""

import asyncio
import logging

import pytest

from helpers import host_peers, reader_of, wait_until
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
        self.launched, self.asked, self.deleted, self.tidied, self.seconds = [], [], [], 0, []
        self.launch_gives, self.delete_gives, self.left, self.all_gone = True, True, [], True
        self.tidying = None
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

    async def launch(self, message, seconds):
        # the job's hooks may come before the gateway's answer
        self.launched.append((message, self.queue.background_text(message), self.reader.is_turn(message)))
        self.seconds.append(seconds)
        if self.launch_gives == "hangs":
            await asyncio.sleep(3600)
        if isinstance(self.launch_gives, asyncio.Future):
            return await self.launch_gives
        if isinstance(self.launch_gives, Exception):
            raise self.launch_gives
        return self.launch_gives

    async def delete(self, key):
        self.deleted.append(key)
        return self.delete_gives

    async def tidy(self, mine):
        self.tidied += 1
        if self.tidying is not None:
            await self.tidying.wait()
        self.mine = mine
        return self.left, self.all_gone

    def take(self, look=1, question=None, seen=SEEN, seconds=15.0):
        """A turn asks, and waits so long at most (real seconds; the clock itself stands)."""
        read = asyncio.ensure_future(self.reader.read(look, "member", seen, question, self.now + seconds))
        self.asked.append((look, read))
        return read

    async def steps(self, count=1):
        for _ in range(count):
            await asyncio.sleep(0)
            await self.reader.clean()
            await self.reader.step()
            await asyncio.sleep(0)

    async def ends(self):
        for _ in range(5):  # an end reaches who waits in a few turns of the loop
            await asyncio.sleep(0)
        return [(look, *read.result()) for look, read in self.asked if read.done()]

    @property
    def job(self):
        return self.launched[-1][0]

    def refused(self, text, job=None):
        with pytest.raises(ToolRefused) as refusal:
            self.reader.say(self.job if job is None else job, text)
        return refusal.value


@pytest.fixture
async def stand(core_db):
    stand = Stand(core_db)
    yield stand
    for _, read in stand.asked:
        read.cancel()
    stand.reader.drop_launches()


async def test_with_no_look_ever_the_gateway_is_asked_nothing(stand):
    """An install where nobody has links: the loops run there too."""
    stand.conn.execute("DELETE FROM link_look")
    stand.conn.execute("DELETE FROM host_message")
    await stand.steps(2)
    assert stand.tidied == 0
    stand.looked()  # the first one, and what an older Core left goes before its run
    stand.take()
    await stand.steps()
    assert (stand.tidied, len(stand.launched)) == (1, 1)


# --- when it starts ---


async def test_it_starts_at_once_beside_the_turn_that_waits(stand):
    stand.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, host_message_id, registered_at, expires_at) "
        "VALUES ('run-1', 'boot-2', 1, 1, 999, ?, ?)",
        (NOW, NOW + 600),
    )
    stand.take(seconds=11.7)
    await stand.steps()
    [(message, text, known)] = stand.launched
    assert (text, known, stand.seconds) == (page_text(SEEN, None), True, [11])
    row = stand.conn.execute("SELECT kind, chat_id, sender_id FROM host_message WHERE id = ?", (message,)).fetchone()
    assert tuple(row) == ("reading", reader_of("personal:member"), reader_of("personal:member"))
    stand.reader.say(message, "A bookcase.")
    assert await stand.ends() == [(1, "ok", "A bookcase.")]


async def test_the_question_goes_with_the_page(stand):
    stand.take(question="is it white?")
    await stand.steps()
    assert [text for _, text, _ in stand.launched] == [page_text(SEEN, "is it white?")]


async def test_a_page_with_its_sites_name_alone_is_not_read(stand):
    stand.take(seen=Look("ok", "vk.com", "VK"))
    await stand.steps()
    assert (stand.launched, await stand.ends()) == ([], [(1, "nothing", "")])


@pytest.mark.parametrize("waits", [False, True])
@pytest.mark.parametrize(("what", "ending"), [("paused", "paused"), ("off", "off")])
async def test_what_is_looked_at_right_before(stand, what, ending, waits):
    stand.up = not waits
    if waits:
        stand.take()
        await stand.steps()
        assert await stand.ends() == []
    if what == "paused":
        stand.paused = True
    else:
        stand.having.clear()
    if not waits:
        stand.take()
    stand.up = True
    await stand.steps()
    assert (stand.launched, await stand.ends()) == ([], [(1, ending, "")])


@pytest.mark.parametrize("comes", [True, False])
@pytest.mark.parametrize("missing", ["host", "boot", "names", "peer", "tidy"])
async def test_what_is_missing_is_waited_for(stand, missing, comes):
    peers = stand.queue.peers
    if missing == "host":
        stand.up = False
    elif missing == "boot":
        stand.boot = None
    elif missing == "names":  # not read yet, while the plugin may still put one in
        stand.names = None
    elif missing == "peer":
        stand.queue.peers = type(peers)(b"key")
    read = stand.take(seconds=0.1)
    await asyncio.sleep(0)
    if missing != "tidy":
        await stand.reader.clean()
    await stand.reader.step()
    assert (stand.launched, await stand.ends()) == ([], [])
    if comes:
        stand.up, stand.boot, stand.names, stand.queue.peers = True, "boot-2", [], peers
        await stand.steps()
        assert len(stand.launched) == 1
    else:
        assert await read == ("busy", "")
        await stand.steps()
        assert stand.launched == []


@pytest.mark.parametrize("gives", [False, None, RuntimeError("MARKER")])
async def test_a_job_the_gateway_does_not_take(stand, gives):
    stand.launch_gives = gives
    stand.take(1)
    await stand.steps()
    assert await stand.ends() == [(1, "busy", "")]
    stand.launch_gives = True
    stand.take(2)
    await stand.steps()
    assert len(stand.launched) == 2


async def test_a_launch_without_an_answer_holds_nobody_longer_than_the_time(stand):
    stand.launch_gives = "hangs"
    first = stand.take(1, seconds=0.05)
    await asyncio.wait_for(stand.steps(), 1)
    assert await first == ("busy", "")
    stand.launch_gives = True
    stand.take(2)
    await stand.steps()
    assert len(stand.launched) == 2


async def test_its_text_may_come_before_the_answer_to_the_launch(stand):
    stand.launch_gives = "hangs"
    read = stand.take()
    step = asyncio.create_task(stand.steps())
    await wait_until(lambda: stand.launched, timeout=1)
    stand.reader.say(stand.job, "A bookcase.")
    assert await read == ("ok", "A bookcase.")
    await asyncio.wait_for(step, 1)


async def test_one_at_a_time(stand):
    stand.take(1)
    second = stand.take(2, seconds=0.1)
    stand.take(3)
    await stand.steps(2)
    first = stand.job
    stand.reader.say(first, "A bookcase.")
    await stand.steps()
    assert len(stand.launched) == 1
    assert await second == ("busy", "")  # each within its own time
    stand.reader.on_end(first, True)
    await stand.steps()
    assert len(stand.launched) == 2
    stand.reader.say(stand.job, "A lamp.")
    assert await stand.ends() == [(1, "ok", "A bookcase."), (2, "busy", ""), (3, "ok", "A lamp.")]


# --- its text ---


async def test_its_text_is_checked_and_taken_once(stand):
    stand.take()
    await stand.steps()
    stand.reader.say(stand.job, "A white bookcase, dear Quaxley: https://a.example")
    assert await stand.ends() == [(1, "ok", "A white bookcase, dear \u2026: \u2026")]
    assert stand.refused("Another").reason == "link over"
    stand.reader.on_end(stand.job, True)
    assert len(await stand.ends()) == 1


async def test_a_name_that_the_page_has_stays(stand):
    stand.take(seen=Look("ok", "example.org", "A book by Quaxley"))
    await stand.steps()
    stand.reader.say(stand.job, "A book by Quaxley.")
    assert await stand.ends() == [(1, "ok", "A book by Quaxley.")]


@pytest.mark.parametrize("empty", ["", "  ", "https://a.example"])
async def test_an_empty_text_says_nothing(stand, empty):
    stand.take()
    await stand.steps()
    stand.reader.say(stand.job, empty)
    assert await stand.ends() == [(1, "nothing", "")]


@pytest.mark.parametrize(("question", "limit"), [(None, 200), ("is it white?", 600)])
async def test_a_text_too_long_may_be_given_again(stand, question, limit):
    stand.take(question=question)
    await stand.steps()
    for text in ("a" * (limit + 1), "a" * 100_000):
        refusal = stand.refused(text)
        assert refusal.reason == "link long"
        assert f"at most {limit} characters" in str(refusal)
    stand.reader.say(stand.job, "a" * limit)
    assert await stand.ends() == [(1, "ok", "a" * limit)]


# --- how it ends without one ---


@pytest.mark.parametrize(("ok", "ending"), [(True, "nothing"), (False, "busy")])
async def test_an_end_without_a_text(stand, ok, ending):
    stand.take(1)
    stand.take(2)
    await stand.steps()
    stand.reader.on_end(stand.job, ok)
    assert await stand.ends() == [(1, ending, "")]
    await stand.steps()
    assert len(stand.launched) == 2


@pytest.mark.parametrize("end", ["heard", "late", "text"])
@pytest.mark.parametrize("what", ["paused", "off"])
async def test_a_pause_and_an_entry_taken_away_during_the_run(stand, what, end):
    read = stand.take(seconds=0.1 if end == "late" else 15.0)
    await stand.steps()
    if what == "paused":
        stand.paused = True
    else:
        stand.having.clear()
    if end == "heard":
        stand.reader.on_end(stand.job, True)
    elif end == "text":
        assert stand.refused("A bookcase.").reason == "link over"
    assert await read == (what, "")


@pytest.mark.parametrize("how", ["late", "cancelled"])
async def test_a_text_nobody_waits_for_any_more(stand, how):
    """The time is over, or the turn was cut: the run's text goes nowhere, and the next page is read at once."""
    read = stand.take(1, seconds=0.05 if how == "late" else 15.0)
    await stand.steps()
    first = stand.job
    if how == "late":
        assert await read == ("busy", "")
    else:
        read.cancel()
        await asyncio.wait({read})
    assert stand.queue.background_text(first) is None
    stand.take(2)
    await stand.steps()
    assert len(stand.launched) == 2  # its end never came
    assert stand.refused("Late.", first).reason == "link over"
    stand.reader.on_end(first, False)
    assert stand.reader.current == stand.job
    stand.reader.say(stand.job, "A lamp.")
    assert await stand.asked[1][1] == ("ok", "A lamp.")


async def test_a_caller_gone_before_its_run_leaves_no_page(stand):
    stand.up = False
    read = stand.take()
    await stand.steps()
    read.cancel()
    await asyncio.wait({read})
    stand.up = True
    await stand.steps()
    assert stand.launched == []


async def test_a_run_gets_one_second_at_least(stand):
    stand.take(seconds=0.4)
    await stand.steps()
    assert stand.seconds == [1]


async def test_a_job_nobody_knows(stand):
    assert stand.reader.is_turn(77) is False
    assert stand.refused("A bookcase.", 77).reason == "link over"
    stand.reader.on_end(77, True)
    assert await stand.ends() == []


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


async def test_a_run_whose_end_never_comes_after_its_text_frees_the_lane_when_its_time_is_over(stand):
    """The gateway was killed right after the text."""
    stand.take(1, seconds=15)
    await stand.steps()
    stand.reader.say(stand.job, "A bookcase.")
    assert await stand.ends() == [(1, "ok", "A bookcase.")]
    first = stand.job
    stand.now += 14
    stand.take(2, seconds=60)
    await stand.steps()
    assert len(stand.launched) == 1
    stand.now += 2
    await stand.steps()
    assert len(stand.launched) == 2
    stand.now += 3
    await stand.steps()
    assert stand.deleted == [link_key(first)]


@pytest.mark.parametrize("answer", [True, False, None])
async def test_a_session_made_by_a_late_launch_is_deleted_after_its_answer(stand, answer):
    """Gone while the gateway has not made it yet would not say gone."""
    stand.launch_gives = asyncio.get_running_loop().create_future()
    read = stand.take(seconds=0.05)
    await stand.steps()
    assert await read == ("busy", "")
    stand.now += 20
    await stand.steps()
    assert stand.deleted == []
    stand.launch_gives.set_result(answer)
    await stand.steps()
    assert stand.deleted == []
    stand.now += 3 if answer else 61
    await stand.steps()
    assert stand.deleted == [link_key(stand.job)]


async def test_a_page_begun_while_what_was_left_is_looked_for_is_none_of_that(stand):
    stand.all_gone = False
    await stand.steps()
    stand.now += 3
    stand.tidying = asyncio.Event()
    cleaning = asyncio.create_task(stand.reader.clean())
    await wait_until(lambda: stand.tidied == 2, timeout=1)
    stand.take()
    await asyncio.sleep(0)
    await stand.reader.step()
    stand.tidying.set()
    await cleaning
    assert stand.mine(link_key(stand.job))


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
    stand.take(seconds=0.05)
    await stand.steps()
    await stand.asked[0][1]
    await stand.steps()
    assert stand.deleted == []  # the gateway ends the run by itself about now
    stand.now += 3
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
    assert not stand.mine(link_key(stand.job - 1))
    for wait in (2, 4, 8):
        stand.now += wait - 1
        await stand.steps()
        before = stand.tidied
        stand.now += 1
        await stand.steps()
        assert stand.tidied == before + 1
    assert stand.mine(link_key(stand.job))  # the page being read now is none of an earlier Core's


async def test_a_job_the_gateway_may_have_taken_after_all_is_looked_for_later(stand):
    """The call timed out in Core, and the session is made after it: gone now would not say gone."""
    stand.launch_gives = None
    stand.take()
    await stand.steps(2)
    assert (await stand.ends(), stand.deleted) == ([(1, "busy", "")], [])
    stand.now += 61
    await stand.steps()
    assert stand.deleted == [link_key(stand.job)]


async def test_the_loops_and_their_stop(stand):
    stop = asyncio.Event()
    runs = [asyncio.create_task(one(stop)) for one in (stand.reader.run, stand.reader.run_cleaning)]
    await asyncio.sleep(0.05)
    read = stand.take()
    await wait_until(lambda: stand.launched, timeout=0.5)  # no tick is waited for
    stand.reader.say(stand.job, "A bookcase.")
    assert await read == ("ok", "A bookcase.")
    stand.reader.on_end(stand.job, True)
    await wait_until(lambda: stand.deleted, timeout=0.5)
    stop.set()
    await asyncio.wait_for(asyncio.gather(*runs), 1)


async def test_a_slow_delete_holds_no_page_up(stand):
    stand.take(1)
    await stand.steps()
    stand.reader.on_end(stand.job, True)
    going = asyncio.Event()

    async def slow(key):
        going.set()
        await asyncio.sleep(3600)

    stand.reader.delete_one = slow
    stop = asyncio.Event()
    runs = [asyncio.create_task(one(stop)) for one in (stand.reader.run, stand.reader.run_cleaning)]
    await asyncio.wait_for(going.wait(), 1)
    stand.take(2)
    await wait_until(lambda: len(stand.launched) == 2, timeout=0.5)
    stop.set()
    await asyncio.wait_for(asyncio.gather(*runs), 1)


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
    assert (await stand.ends())[-1] == (2, "busy", "")
    for word in ("MARKER", "example.org"):
        assert not [line for line in told if word in line]


def test_how_long():
    assert module.LAUNCH_SECONDS == 60.0


# --- the runs of the pages that are watched (#1125): a person's question goes first ---


def judge(stand, text="1. 199 €", count=3, seconds=60.0, accept=lambda state, lines: None):
    run = asyncio.ensure_future(stand.reader.judge("member", text, count, stand.now + seconds, accept))
    stand.asked.append(("judge", run))
    return run


async def test_a_run_that_judges_gets_the_text_and_answers_with_lines(stand):
    judge(stand)
    await stand.steps()
    [(message, text, known)] = stand.launched
    assert (text, known, stand.reader.judges(message)) == ("1. 199 €", True, True)
    stand.reader.judged(message, "so", [2, 1, 2])
    assert await stand.ends() == [("judge", "ok", '["so", [2, 1]]')]


async def test_what_it_answers_is_checked(stand):
    judge(stand, accept=lambda state, lines: "None names a price under 200." if state == "so" else None)
    await stand.steps()
    for state, lines, why in [
        ("maybe", [], "state"),
        ("not_yet", [4], "1 to 3"),
        ("not_yet", [0], "1 to 3"),
        ("not_yet", [True], "1 to 3"),
        ("so", [1], "under 200"),
    ]:
        with pytest.raises(ToolRefused, match=why):
            stand.reader.judged(stand.job, state, lines)
    assert await stand.ends() == []
    stand.reader.judged(stand.job, "not_here", [1])
    assert await stand.ends() == [("judge", "ok", '["not_here", [1]]')]


async def test_four_lines_are_too_many(stand):
    judge(stand, count=9)
    await stand.steps()
    with pytest.raises(ToolRefused, match="three"):
        stand.reader.judged(stand.job, "so", [1, 2, 3, 4])


async def test_each_run_answers_in_its_own_way(stand):
    judge(stand)
    await stand.steps()
    assert str(stand.refused("It is cheaper!")) == "this run judges lines: judge_lines"
    stand.reader.judged(stand.job, "not_yet", [])
    stand.reader.on_end(stand.job, True)
    stand.take()
    await stand.steps()
    assert not stand.reader.judges(stand.job)
    with pytest.raises(ToolRefused, match="link_text"):
        stand.reader.judged(stand.job, "so", [1])


async def test_a_persons_question_ends_a_run_that_judges_and_starts_at_once(stand):
    judge(stand)
    await stand.steps()
    judging = stand.job
    stand.take()
    await stand.steps()
    assert await stand.ends() == [("judge", "later", "")]
    assert len(stand.launched) == 2
    assert stand.launched[1][1] == page_text(SEEN, None)
    with pytest.raises(ToolRefused, match="over"):
        stand.reader.judged(judging, "so", [1])
    stand.now += 5
    await stand.steps()
    assert stand.deleted == [link_key(judging)]


async def test_a_run_that_has_judged_and_talks_on_holds_nobody_up(stand):
    """Its end may come a minute later, and a person's look has fifteen seconds."""
    run = asyncio.ensure_future(stand.reader.judge("member", "1. 199 €", 1, stand.now + 60.0, lambda *_: None))
    stand.asked.append(("judge", run))
    await stand.steps()
    judging = stand.job
    stand.reader.judged(judging, "not_yet", [])
    assert (await run)[0] == "ok"
    stand.take(seconds=15.0)
    await stand.steps()
    assert len(stand.launched) == 2
    assert stand.reader.current != judging
    stand.reader.on_end(judging, True)  # and its late end ends nothing of theirs
    assert stand.reader.current is not None


async def test_a_run_that_judges_waits_until_no_person_does(stand):
    stand.up = False
    judge(stand)
    await asyncio.sleep(0)
    stand.take()
    stand.up = True
    await stand.steps()
    assert [text for _, text, _ in stand.launched] == [page_text(SEEN, None)]
    stand.reader.say(stand.job, "A bookcase.")
    stand.reader.on_end(stand.job, True)
    await stand.steps()
    assert [text for _, text, _ in stand.launched][1:] == ["1. 199 €"]


async def test_a_person_whose_reader_is_not_there_yet_is_waited_for_too(stand):
    peers, stand.queue.peers = stand.queue.peers, type(stand.queue.peers)(b"key")
    stand.take()
    judge(stand)
    await stand.steps()
    assert stand.launched == []
    stand.queue.peers = peers
    await stand.steps()
    assert len(stand.launched) == 1


async def test_one_that_judges_lets_no_other_go(stand):
    judge(stand)
    await stand.steps()
    judge(stand, text="2")
    await stand.steps()
    assert (len(stand.launched), await stand.ends()) == (1, [])


async def test_sessions_of_an_earlier_core_go_also_where_only_pages_are_watched(stand):
    stand.conn.execute("DELETE FROM link_look")
    stand.conn.execute("DELETE FROM host_message")
    stand.conn.execute(
        "INSERT INTO watch(person_id, message_id, what, state, until_at, ok_at, made_at) "
        "VALUES ('member', 1, 'price', 'on', 1, 1, 1)"
    )
    await stand.steps()
    assert stand.tidied == 1
