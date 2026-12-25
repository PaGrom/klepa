"""#999: a time when Telegram is slow to take the bot's messages is seen, and a reminder comes once in it."""

import asyncio
import json
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER, wait_until
from klepa_core.events import EventLog
from klepa_core.gatekeeper import outbox
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.recurrence import Rule
from klepa_core.reminders import CATCH_UP_SECONDS, Reminders
from klepa_core.slowsends import FORGET_SECONDS, LATE_SECONDS, SlowSends
from klepa_core.telegram import client

ZONE = ZoneInfo("Europe/Berlin")


class Stand:
    def __init__(self, cfg, conn, api):
        self.cfg, self.conn = cfg, conn
        self.now = datetime(2027, 1, 15, 9, tzinfo=ZONE).timestamp()
        self.events = EventLog(conn)
        self.shown = []  # each change of it
        self.slow = SlowSends(self.events, clock=self.clock)
        self.outbox = Outbox(conn, api, self.events, clock=self.clock)
        self.outbox.slow = self.slow
        members = {member.person_id: member for member in cfg.members}
        self.reminders = Reminders(
            conn, self.outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, self.events, clock=self.clock
        )

    def clock(self):
        return self.now

    def later(self, seconds):
        self.now += seconds
        self.slow.look()
        if self.slow.shown != (self.shown[-1] if self.shown else False):
            self.shown.append(self.slow.shown)

    def told(self):
        rows = self.conn.execute("SELECT kind, data FROM event_log WHERE kind LIKE 'telegram_slow%' ORDER BY id")
        return [(row["kind"], json.loads(row["data"])) for row in rows]

    def remind(self, **kw):
        fields = {
            "rule": Rule("once"), "until_done": False, "at": time(10), "exact": True, "night_ok": False
        } | kw  # fmt: skip
        self.reminders.create(
            creator="owner", recipients=["owner"], text="take the pill", start=date(2027, 1, 15), private=False,
            run_id=None, **fields,
        )  # fmt: skip
        self.now = datetime(2027, 1, 15, 10, 0, 1, tzinfo=ZONE).timestamp()

    async def work(self, times, seconds=9):
        for _ in range(times):
            self.reminders.step()
            at = datetime.fromtimestamp(self.now, UTC).isoformat(timespec="milliseconds")  # the stand's time, not today
            self.conn.execute("UPDATE outbound SET created_at = ? WHERE state = 'PENDING'", (at,))
            await self.outbox.send_due()
            self.later(seconds)

    def states(self):
        rows = self.conn.execute("SELECT state, last_error FROM outbound WHERE idempotency_key LIKE 'reminder:%'")
        return [tuple(row) for row in rows]


@pytest.fixture
def stand(core_db, api):
    cfg, conn, _ = core_db
    return Stand(cfg, conn, api)


def pills(fake_tg):
    return [sent["params"]["text"] for sent in fake_tg.sent if "pill" in sent["params"]["text"]]


# ---- what counts as slow --------------------------------------------------------------------------------------------
def test_a_send_that_takes_long_is_told_once_and_its_end_too(stand):
    stand.slow.began("a")
    stand.later(LATE_SECONDS - 1)
    assert (stand.told(), stand.slow.shown) == ([], False)
    stand.later(1)
    stand.later(5)
    assert (stand.told(), stand.shown) == ([("telegram_slow", {"why": "late"})], [True])
    stand.slow.ended("a", through=True)
    stand.later(5)
    stand.later(5)
    assert stand.told()[1:] == [("telegram_slow_over", {"seconds": round(LATE_SECONDS) + 10})]
    assert stand.shown == [True, False]


def test_a_refusal_is_in_the_log_at_once_and_on_the_card_after_a_minute(stand):
    """A refusal of a few seconds is not worth a card that is edited twice, while Telegram asks for fewer calls."""
    stand.slow.began("a")
    stand.slow.refused("a")
    stand.later(1)
    assert (stand.told(), stand.shown) == ([("telegram_slow", {"why": "refused"})], [])
    stand.slow.ended("a", through=True)
    stand.later(5)
    assert ([kind for kind, _ in stand.told()], stand.shown) == (["telegram_slow", "telegram_slow_over"], [])


def test_it_is_over_only_when_something_got_through_and_nothing_waits(stand):
    for key in ("a", "b"):
        stand.slow.began(key)
        stand.slow.refused(key)
    stand.later(LATE_SECONDS)
    stand.slow.ended("a", through=True)
    stand.later(5)
    assert stand.slow.shown
    stand.slow.ended("b", through=False)  # it broke off: that is no sign of a recovery
    stand.later(5)
    assert stand.slow.shown
    stand.slow.began("c")
    stand.slow.ended("c", through=True)
    stand.later(5)
    assert not stand.slow.shown


def test_what_is_never_heard_of_again_is_forgotten(stand):
    """An answer OpenClaw never reports, or a withdrawn send, holds the line on the card for some minutes at most."""
    stand.slow.began("a")
    stand.later(LATE_SECONDS)
    assert stand.slow.shown
    stand.later(FORGET_SECONDS - LATE_SECONDS)
    stand.later(1)
    assert not stand.slow.shown


def test_a_later_send_that_got_through_outweighs_one_never_reported(stand):
    """An answer OpenClaw dropped without a word: Telegram takes what came after it."""
    stand.slow.began("lost")
    stand.slow.began("refused")
    stand.slow.refused("refused")
    stand.later(LATE_SECONDS)
    stand.slow.began("next")
    stand.slow.ended("next", through=True)
    stand.later(5)
    assert stand.slow.shown  # the refused one still waits
    stand.slow.ended("refused", through=True)
    stand.later(5)
    assert not stand.slow.shown


def test_only_those_that_still_wait_are_kept(stand):
    for key in ("one:a", "one:b", "two:a"):
        stand.slow.began(key)
        stand.slow.refused(key)
    stand.later(FORGET_SECONDS - 1)
    stand.slow.only("one:", {"one:a"})
    stand.later(2)
    assert set(stand.slow._sends) == {"one:a"}  # "one:b" waits no more, "two:a" was not heard of for too long


def test_quick_sends_leave_no_trace(stand):
    for n in range(5):
        stand.slow.began(str(n))
        stand.later(1)
        stand.slow.ended(str(n), through=True)
    stand.later(2 * FORGET_SECONDS)
    assert (stand.told(), stand.shown) == ([], [])


# ---- Core's own sends -----------------------------------------------------------------------------------------------
async def test_the_outbox_tells_of_a_refused_send(stand, fake_tg):
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests: retry after 8", retry_after=8)
    stand.outbox.enqueue_text("k", OWNER, "x")
    await stand.outbox.send_due()
    stand.later(9)
    assert stand.told() == [("telegram_slow", {"why": "refused"})]
    await stand.outbox.send_due()
    stand.later(5)
    assert [kind for kind, _ in stand.told()] == ["telegram_slow", "telegram_slow_over"]


async def test_a_refusal_of_the_words_is_no_slowness(stand, fake_tg):
    fake_tg.fail("sendMessage", status=400, description="Bad Request: message is too long")
    stand.outbox.enqueue_text("k", OWNER, "x")
    await stand.outbox.send_due()
    stand.later(LATE_SECONDS)
    assert (stand.told(), stand.slow.shown) == ([], False)


async def test_the_look_goes_on_by_itself(stand, monkeypatch):
    monkeypatch.setattr("klepa_core.slowsends.LOOK_SECONDS", 0.01)
    stop = asyncio.Event()
    task = asyncio.ensure_future(stand.slow.run(stop))
    stand.slow.began("a")
    stand.now += LATE_SECONDS
    await asyncio.sleep(0.1)
    stop.set()
    await task
    assert stand.slow.shown


# ---- a reminder in such a time --------------------------------------------------------------------------------------
def test_a_held_message_is_waited_for_as_long_as_openclaw_does():
    """The server held each call for some 28 s; Core gave up after 30, and took it for a send of unknown fate."""
    assert client.SEND_SECONDS == 60


async def test_a_reminder_held_and_refused_three_times_comes_once(stand, fake_tg, monkeypatch):
    monkeypatch.setattr(client, "SEND_SECONDS", 1.0)
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests: retry after 8", retry_after=8, times=3,
                 hold=0.2)  # fmt: skip
    fake_tg.fail("sendMessage", status=200, hold=0.2)
    stand.remind()
    await stand.work(3)
    assert (pills(fake_tg), stand.states()) == ([], [("RETRY_WAIT", "TooManyRequests")])
    await stand.work(6)
    assert pills(fake_tg) == ["Reminder: take the pill"]
    assert [state for state, _ in stand.states()] == ["CONFIRMED"]


async def test_a_refused_reminder_waits_as_long_as_telegram_says(stand, fake_tg):
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests: retry after 600", retry_after=600)
    stand.remind()
    await stand.work(5, seconds=100)
    assert fake_tg.calls.count("sendMessage") == 1
    await stand.work(2, seconds=100)
    assert pills(fake_tg) == ["Reminder: take the pill"]


async def test_the_repeat_of_an_unknown_reminder_is_refused_twice_and_still_comes(stand, fake_tg, monkeypatch):
    monkeypatch.setattr(client, "SEND_SECONDS", 0.2)
    fake_tg.fail("sendMessage", status=429, description="late", retry_after=8, hold=0.6)
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests: retry after 8", retry_after=8, times=2)
    stand.remind()
    await stand.work(8)
    assert [state for state, _ in stand.states()] == ["UNKNOWN", "CONFIRMED"]
    [text] = pills(fake_tg)
    assert text.endswith(stand.cfg.locale.text("reminder_duplicate"))


async def test_a_refused_reminder_gives_way_to_its_repeat(stand, fake_tg):
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=7200)
    stand.remind(until_done=True)
    await stand.work(1)
    stand.later(3600)  # it comes again hourly until done
    await stand.work(2)
    stand.later(7200 - 3600)
    await stand.outbox.send_due()
    assert len(pills(fake_tg)) == 1
    assert stand.states()[0] == ("FAILED", "withdrawn")


async def test_a_reminder_refused_for_a_day_is_given_up_and_the_owner_can_see_it(stand, fake_tg):
    from klepa_core.health import UNDELIVERED

    fake_tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=60, times=1000)
    stand.remind()
    await stand.work(1)
    stand.now += CATCH_UP_SECONDS - 60
    await stand.work(1)
    assert stand.states() == [("RETRY_WAIT", "TooManyRequests")]
    stand.now += 120
    await stand.work(2)
    assert stand.states() == [("FAILED", "late")]
    count = stand.conn.execute(f"SELECT COUNT(*) FROM outbound WHERE {UNDELIVERED}", ("2000",)).fetchone()[0]
    assert count == 1
    kinds = [row[0] for row in stand.conn.execute("SELECT kind FROM event_log")]
    assert kinds.count("reminder_undelivered") == 1


def refuse(fake_tg, times=1, retry_after=60):
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=retry_after, times=times)


@pytest.mark.parametrize("what", ["done", "done by a mark alone", "moved", "cancelled"])
async def test_a_refused_reminder_no_longer_wanted_never_comes(stand, fake_tg, what):
    refuse(fake_tg)
    stand.remind(until_done=True)
    await stand.work(1)
    [row] = stand.conn.execute("SELECT id, item_id FROM reminder").fetchall()
    if what == "done":
        stand.reminders.done_item("owner", int(row["item_id"]), None, undo=False)
    elif what == "done by a mark alone":  # whoever writes it, and whether or not they think of the outbox
        stand.conn.execute(
            "INSERT INTO item_done(item_id, occurrence, done_by, done_at) "
            "SELECT ?, item_occurrence, 'owner', ? FROM reminder_firing",
            (row["item_id"], stand.now),
        )
    elif what == "moved":
        stand.reminders.move("owner", int(row["id"]), date(2027, 1, 16), time(11))
    else:
        stand.reminders.cancel("owner", int(row["id"]))
    await stand.work(3, seconds=60)
    assert (pills(fake_tg), stand.states()) == ([], [("FAILED", "withdrawn")])


async def test_a_refused_reminder_gives_way_to_the_next_occurrence(stand, fake_tg):
    refuse(fake_tg, retry_after=24 * 3600 - 60)
    stand.remind(rule=Rule("daily"))
    await stand.work(1)
    stand.now = datetime(2027, 1, 16, 10, 0, 1, tzinfo=ZONE).timestamp()
    await stand.work(2)
    assert len(pills(fake_tg)) == 1
    assert [state for state, _ in stand.states()] == ["FAILED", "CONFIRMED"]


@pytest.mark.parametrize(
    ("exact", "night_ok", "refused", "comes"),
    [
        (False, False, 300, (8, 0)),  # flexible: not at night
        (True, False, 300, (23, 3)),  # an exact time, some minutes late: it still counts
        (True, False, 7200, (8, 0)),  # hours late: nobody is woken by it
        (True, True, 7200, (0, 58)),  # the person allowed the night
    ],
)
async def test_a_refused_reminder_keeps_the_night_rule(stand, fake_tg, exact, night_ok, refused, comes):
    refuse(fake_tg, retry_after=refused)
    stand.remind(at=time(22, 58), exact=exact, night_ok=night_ok)
    stand.now = datetime(2027, 1, 15, 22, 58, 1, tzinfo=ZONE).timestamp()
    for _ in range(11 * 60):
        await stand.work(1, seconds=60)
        if pills(fake_tg):
            break
    came = datetime.fromtimestamp(stand.now - 60, ZONE)
    assert (came.hour, came.minute) in (comes, (comes[0], comes[1] + 1))
    assert len(pills(fake_tg)) == 1


async def test_many_refusals_and_then_a_lost_connection_do_not_end_a_reminder(stand, fake_tg, monkeypatch):
    """Twenty tries are for a send that cannot leave: Telegram's "not now" is not one of them."""
    refuse(fake_tg, times=30, retry_after=8)
    stand.remind()
    await stand.work(30)
    sends = stand.outbox.api.send_message

    async def lost(*args, **kw):
        raise client.NotSent("sendMessage")

    monkeypatch.setattr(stand.outbox.api, "send_message", lost)
    await stand.work(1)
    assert stand.states() == [("RETRY_WAIT", "NotSent")]
    monkeypatch.setattr(stand.outbox.api, "send_message", sends)
    await stand.work(1)
    assert len(pills(fake_tg)) == 1


async def while_held(stand, act):
    """`act` happens while Telegram holds the send, which it then refuses."""
    sending = asyncio.create_task(stand.outbox.send_due())
    await wait_until(lambda: stand.states() and stand.states()[0][0] == "SENDING")
    act()
    await sending


@pytest.mark.parametrize("what", ["done", "cancelled", "repeated"])
async def test_what_happens_while_a_send_is_held_counts(stand, fake_tg, what):
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=8, hold=0.3)
    stand.remind(until_done=True)
    stand.reminders.step()
    at = datetime.fromtimestamp(stand.now, UTC).isoformat(timespec="milliseconds")
    stand.conn.execute("UPDATE outbound SET created_at = ?", (at,))
    [row] = stand.conn.execute("SELECT id, item_id FROM reminder").fetchall()

    def act():
        if what == "done":
            stand.reminders.done_item("owner", int(row["item_id"]), None, undo=False)
        elif what == "cancelled":
            stand.reminders.cancel("owner", int(row["id"]))
        else:
            stand.later(3600)
            stand.reminders.step()

    await while_held(stand, act)
    await stand.work(3, seconds=60)
    assert len(pills(fake_tg)) == (1 if what == "repeated" else 0)
    assert stand.states()[0] == ("FAILED", "withdrawn")


async def test_yesterday_marked_done_leaves_todays_refused_reminder(stand, fake_tg):
    stand.remind(rule=Rule("daily"))
    await stand.work(1)
    stand.now = datetime(2027, 1, 16, 10, 0, 1, tzinfo=ZONE).timestamp()
    refuse(fake_tg)
    await stand.work(1)
    [item] = stand.conn.execute("SELECT item_id FROM reminder").fetchone()
    stand.reminders.done_item("owner", int(item), date(2027, 1, 15), undo=False)
    await stand.work(2, seconds=60)
    assert len(pills(fake_tg)) == 2


async def test_a_refused_send_is_waited_for_as_long_as_it_waits(stand, fake_tg):
    refuse(fake_tg, times=2, retry_after=3000)
    stand.outbox.enqueue_text("a", 1, "one")
    stand.outbox.enqueue_text("b", 1, "two")
    await stand.work(4, seconds=600)
    assert stand.slow.shown  # longer than what is not heard of
    stand.outbox.withdraw("a")
    await stand.work(3, seconds=600)
    assert (stand.outbox.state("b"), stand.slow.shown) == ("CONFIRMED", False)


async def test_a_withdrawn_send_is_waited_for_no_more(stand, fake_tg):
    refuse(fake_tg, retry_after=3000)
    stand.outbox.enqueue_text("a", 1, "one")
    await stand.work(8)
    assert stand.slow.shown
    stand.outbox.withdraw("a")
    stand.outbox.enqueue_text("b", 1, "two")
    await stand.work(2)
    assert not stand.slow.shown


async def test_a_stop_waits_for_no_more_than_the_send_under_way(stand, fake_tg, monkeypatch):
    monkeypatch.setattr(outbox, "STOP_SECONDS", 0.2)
    fake_tg.fail("sendMessage", status=200, hold=3.0, times=3)
    for key in "abc":
        stand.outbox.enqueue_text(key, 1, key)
    stop = asyncio.Event()
    running = asyncio.create_task(stand.outbox.run(stop))
    await wait_until(lambda: stand.outbox.state("a") == "SENDING")
    stop.set()
    await asyncio.wait_for(running, 1.0)
    assert [stand.outbox.state(key) for key in "abc"] == ["UNKNOWN", "PENDING", "PENDING"]


async def test_a_reminder_cut_by_a_stop_comes_after_the_start(stand, fake_tg, monkeypatch):
    """It may have left or not, as one whose answer never came. (One a crash cut is never sent again by itself.)"""
    monkeypatch.setattr(outbox, "STOP_SECONDS", 0.1)
    fake_tg.fail("sendMessage", status=429, description="Too Many Requests", retry_after=8, hold=0.4)
    stand.remind()
    stand.reminders.step()
    stop = asyncio.Event()
    running = asyncio.create_task(stand.outbox.run(stop))
    await wait_until(lambda: stand.states()[0][0] == "SENDING")
    stop.set()
    await running
    stand.outbox.recover()
    await stand.work(2)
    [text] = pills(fake_tg)
    assert text.endswith(stand.cfg.locale.text("reminder_duplicate"))


async def test_a_reminder_put_off_till_morning_gives_way_to_its_repeat(stand, fake_tg):
    """Both are due as the quiet hours end, and either loop may look first."""
    refuse(fake_tg, retry_after=1800)
    stand.remind(at=time(22, 50), exact=False, until_done=True)
    stand.now = datetime(2027, 1, 15, 22, 50, 1, tzinfo=ZONE).timestamp()
    await stand.work(10, seconds=600)
    assert pills(fake_tg) == []
    stand.now = datetime(2027, 1, 16, 8, 0, 1, tzinfo=ZONE).timestamp()
    await stand.outbox.send_due()
    await stand.work(2)
    assert len(pills(fake_tg)) == 1


# ---- the wiring -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("one_bot", [True, False])
def test_every_sender_of_the_family_bot_is_watched(one_bot):
    from types import SimpleNamespace as Some

    from klepa_core.app import _slow_sends

    health, outbox, service, adapter = Some(), Some(), Some(slow=None), Some()
    slow = _slow_sends(Some(service_in_family=one_bot), None, health, outbox, service, Some(adapter=adapter))
    assert outbox.slow is adapter.slow is slow
    assert service.slow is (slow if one_bot else None)
    assert health.telegram_slow() is False
    slow.shown = True
    assert health.telegram_slow() is True
