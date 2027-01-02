"""The card of a new version says what it brings, before the button (#1267): the lines come from the release, checked
against its sum; the owner's reader words them; and no card waits for the words for long."""

import asyncio
import contextlib
import dataclasses
import hashlib
import json
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER, wait_until
from klepa_core import __version__, releasecard, releases
from klepa_core.changelog import NAME
from klepa_core.events import EventLog
from klepa_core.locale import load_locale
from klepa_core.releasecard import ReleaseCard
from klepa_core.whatsnew import WAIT_SECONDS, NewsRefused, WhatsNew
from test_check_updates import CHECK, NEWER, Chat
from test_status_card import stand  # noqa: F401
from test_whatsnew import log_of

V = NEWER.version
REMIND = "A reminder can come once."
MAIL = "Mail of 3 boxes is read together."
OWN = "The new one sees more in your papers."
SAFE = "A hole in the lock is closed."
WORDS = "You can have a reminder that comes only once."


class Out:
    """A release on GitHub, a reader that words what is queued, and the chat the card goes to."""

    def __init__(self, chat):
        self.chat, self.conn = chat, chat.stand.conn
        self.files, self.asked, self.reads, self.gate = {}, [], True, None
        self.get_of = {}  # the files of other versions
        self.writes = (WORDS, ["n1"])  # None: the turn fails
        self.on = set()
        self.publish((V, "2027-01-01", "Added", REMIND, None))
        self.again()

    def again(self):
        """Core starts."""
        cfg, now = self.chat.stand.cfg, lambda: self.chat.stand.now
        events = EventLog(self.conn)
        self.news = WhatsNew(self.conn, events, "owner", lambda need: need in self.on, locale=cfg.locale, clock=now)
        self.news.turns = True
        self.paused = False
        self.card = ReleaseCard(
            cfg, self.news, self.chat.bot.offer_release, events, paused=lambda: self.paused, get=self.get, clock=now
        )
        self.card.busy = self.chat.bot.upgrading
        self.chat.bot.card = self.card

    def publish(self, *parts, total=None):
        body = log_of(*((v, kind, text, needs) for v, _, kind, text, needs in parts)).encode()
        digest = total or hashlib.sha256(body).hexdigest()
        self.files = {NAME: body, "SHA256SUMS": f"{'0' * 64}  install.sh\n{digest}  {NAME}\n".encode()}

    def get(self, url):
        name = url.rpartition("/")[2]
        version = next(one for one in (V, *self.get_of) if url == releases.asset_url(one, name))
        self.asked.append(name)
        files = self.get_of.get(version, self.files)
        if name not in files:
            raise OSError("404")
        return files[name]

    async def reader(self):
        """The owner's reader: one turn for what is queued."""
        while True:
            row = self.conn.execute("SELECT id FROM news_unit WHERE state = 'queued'").fetchone()
            if row is not None and self.reads:
                self.conn.execute("UPDATE news_unit SET state = 'running' WHERE id = ?", (row[0],))
                if self.gate is not None:
                    await self.gate.wait()
                if self.writes is None:
                    self.conn.execute("UPDATE news_unit SET state = 'failed' WHERE id = ?", (row[0],))
                else:
                    with contextlib.suppress(NewsRefused):  # given up meanwhile
                        self.news.write(row[0], *self.writes)
            await asyncio.sleep(0.005)

    def units(self):
        return [tuple(row) for row in self.conn.execute("SELECT state, lines FROM news_unit ORDER BY id")]

    def marks(self):
        return {row[0] for row in self.conn.execute("SELECT name FROM news_told")}

    def logged(self, kind):
        return self.conn.execute("SELECT count(*) FROM event_log WHERE kind = ?", (kind,)).fetchone()[0]

    def text(self, key, **fields):
        return self.chat.say("release_card", version=V, news=self.chat.say(key, url=NEWER.url, **fields))

    async def look(self):
        """The daily look finds the release, and the card's loop has its turns until the card went."""
        await self.chat.bot.check_releases("2027-01-01", latest=lambda: NEWER)
        await self.loop()

    async def loop(self, until=None):
        stop = asyncio.Event()
        task = asyncio.create_task(self.card.run(stop))
        try:
            await wait_until(until or (lambda: self.card.found is None), timeout=10)
        finally:
            stop.set()
            await task
        await self.chat.stand.settle()


@pytest.fixture
async def out(stand, monkeypatch):  # noqa: F811
    monkeypatch.setattr(releasecard, "LOOK_EVERY", 0.01)
    monkeypatch.setattr(releasecard, "POLL_SECONDS", 0.005)
    chat = Chat(stand)
    await stand.morning("2027-01-01")
    out = Out(chat)
    reader = asyncio.create_task(out.reader())
    yield out
    reader.cancel()


def last(out):
    return out.chat.texts()[-1]


# ---- what the card says ----------------------------------------------------------------------------------------------
async def test_the_card_brings_klepas_words_and_the_two_buttons(out):
    await out.look()
    assert last(out) == out.text("release_new", news=WORDS)
    assert NEWER.url in last(out)
    buttons = [[out.chat.say("upgrade_button"), out.chat.say("upgrade_later_button")]]
    assert out.chat.labels(out.chat.tg.sent[-1]["params"]) == buttons
    assert out.units() == [("written", json.dumps([REMIND]))]
    assert f"offered:{V}" in out.marks()


async def test_it_tells_of_what_comes_with_it_for_this_family_alone(out):
    out.publish(
        ("99.0.1", "2027-01-02", "Added", "Of a version after it.", None),
        (V, "2027-01-01", "Fixed", SAFE, None),
        (V, "2027-01-01", "Added", MAIL, "mail"),
        (V, "2027-01-01", "Added", REMIND, "owner"),
        (V, "2027-01-01", "Added", "For a thing of later days.", "robot-arm"),
        (V, "2027-01-01", "Added", "Look at https://evil.example for more.", None),
        ("0.0.1", "2026-01-01", "Added", "What is here long since.", None),
    )
    out.on = {"owner"}
    await out.look()
    assert out.units() == [("written", json.dumps([REMIND, SAFE]))]  # a repair last
    assert out.logged("release_lines_left_out") == 1


async def test_nothing_worth_telling_is_said(out):
    out.writes = ("", [])
    await out.look()
    assert last(out) == out.text("release_nothing")
    assert f"offered:{V}" in out.marks()


async def test_with_no_line_for_this_family_no_turn_runs(out):
    out.publish((V, "2027-01-01", "Added", MAIL, "mail"))
    await out.look()
    assert last(out) == out.text("release_nothing")
    assert out.units() == []


async def test_one_that_makes_klepa_safer_is_not_called_nothing(out):
    out.writes = ("", [])
    out.publish((V, "2027-01-01", "Security", SAFE, None))
    await out.look()
    assert last(out) == out.text("release_safer")


# ---- without words ---------------------------------------------------------------------------------------------------
def no_reader(out):
    out.news.turns = False


def used_up(out):
    out.news.limited = lambda: True


def paused(out):
    out.paused = True


def failed(out):
    out.writes = None


@pytest.mark.parametrize("why", [no_reader, used_up, paused, failed])
async def test_without_words_english_shows_the_lines_and_another_language_says_where_they_are(out, why):
    why(out)
    out.publish(*((V, "2027-01-01", "Added", f"{REMIND[:-1]} in way {n}.", None) for n in range(1, 5)))
    await out.look()
    three = "\n".join(f"{REMIND[:-1]} in way {n}." for n in range(1, 4))
    assert last(out) == out.text("release_new", news=three)
    assert f"offered:{V}" in out.marks()


@pytest.mark.parametrize("why", [no_reader, used_up, paused, failed])
async def test_in_another_language_it_says_where_to_read_it(out, why):
    speaks(out, "ru")
    why(out)
    await out.look()
    assert last(out) == out.text("release_unsaid")
    assert REMIND not in last(out)
    assert f"offered:{V}" not in out.marks()  # so they are told after the upgrade


def speaks(out, code):
    cfg = dataclasses.replace(out.chat.stand.cfg, locale=load_locale(code))
    out.chat.stand.cfg = out.chat.bot.cfg = cfg
    out.again()


async def test_the_words_are_waited_for_three_minutes(out):
    speaks(out, "ru")
    out.gate = asyncio.Event()
    await out.chat.bot.check_releases("2027-01-01", latest=lambda: NEWER)
    sent = len(out.chat.texts())
    loop = asyncio.create_task(out.loop())
    await wait_until(lambda: [state for state, _ in out.units()] == ["running"])
    out.chat.stand.now += WAIT_SECONDS - 1
    await asyncio.sleep(0.05)
    assert len(out.chat.texts()) == sent
    out.chat.stand.now += 1
    await loop
    assert last(out) == out.text("release_unsaid")
    assert [state for state, _ in out.units()] == ["failed"]


@pytest.mark.parametrize("gone", [NAME, "SHA256SUMS"])
async def test_a_release_without_the_file_or_github_away(out, gone):
    del out.files[gone]
    await out.look()
    assert last(out) == out.text("release_unsaid")
    assert out.units() == []


async def test_a_release_from_before_the_file_had_a_sum(out):
    out.files["SHA256SUMS"] = f"{'0' * 64}  install.sh\n".encode()
    await out.look()
    assert last(out) == out.text("release_unsaid")
    assert NAME not in out.asked  # with nothing to check it against it is not even fetched


async def test_a_wrong_sum_is_logged_and_the_card_points_to_no_news(out):
    out.publish((V, "2027-01-01", "Added", REMIND, None), total="1" * 64)
    await out.look()
    assert last(out) == out.chat.say("release_offer", version=V, url=NEWER.url)
    assert out.logged("release_notes_refused") == 1
    assert out.units() == []


async def test_whatever_breaks_the_card_goes(out, monkeypatch):
    monkeypatch.setattr(out.news, "theirs", lambda lines: 1 / 0)
    await out.look()
    assert last(out) == out.chat.say("release_offer", version=V, url=NEWER.url)


# ---- what stays untold -----------------------------------------------------------------------------------------------
async def test_while_earlier_news_wait_for_an_upgrade_the_card_takes_none_away(out, tmp_path):
    """The last upgrade told nothing, for Klepa was paused: after this one all of it is told, the card's news again."""
    own = tmp_path / NAME
    own.write_text(log_of((__version__, "Added", OWN, None)))
    out.news.path = own
    out.news.since("0.0.1")
    await out.look()
    assert last(out) == out.text("release_new", news=WORDS)
    await out.chat.press(out.chat.tg.sent[-1], out.chat.say("upgrade_button"))
    assert not {name for name in out.marks() if ":" in name}


@pytest.mark.parametrize("kind", ["Added", "Security"])
async def test_lines_that_were_held_back_are_not_called_nothing(out, kind):
    """The rules of a later Klepa may let them through: she tells them after the upgrade."""
    out.publish((V, "2027-01-01", kind, "Look at https://evil.example for more.", None))
    await out.look()
    assert last(out) == out.text("release_unsaid")
    assert f"offered:{V}" not in out.marks()


async def test_lines_that_were_held_back_beside_others_are_told_after_the_upgrade(out):
    out.publish(
        (V, "2027-01-01", "Added", REMIND, None),
        (V, "2027-01-01", "Added", "Look at https://evil.example for more.", None),
    )
    await out.look()
    assert last(out) == out.text("release_new", news=WORDS)
    assert f"offered:{V}" not in out.marks()


# ---- once, and at which hour -----------------------------------------------------------------------------------------
async def test_the_look_itself_waits_for_nothing_and_offers_a_version_once(out):
    out.gate = asyncio.Event()
    sent = len(out.chat.texts())
    await asyncio.wait_for(out.chat.bot.check_releases("2027-01-01", latest=lambda: NEWER), 1)
    assert out.asked == []
    out.gate.set()
    await out.loop()
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    assert out.card.found is None
    assert len(out.chat.texts()) == sent + 1


async def test_after_a_restart_the_next_look_offers_it_and_no_old_turn_goes_on(out):
    out.reads = False
    await out.chat.bot.check_releases("2027-01-01", latest=lambda: NEWER)
    await out.loop(until=lambda: out.units())
    sent = len(out.chat.texts())
    out.chat.again()
    out.again()
    out.news.begin()
    assert [state for state, _ in out.units()] == ["failed"]
    out.reads = True
    out.chat.stand.now += 86_400
    await out.look()
    assert out.chat.texts()[sent:] == [out.text("release_new", news=WORDS)]


def at(out, hour, minute, *, day=2, look="10:30"):
    """The family's clock, quiet from 23:00 to 08:00."""
    cfg = out.chat.stand.cfg
    when = time.fromisoformat(look)
    cfg = dataclasses.replace(cfg, quiet_hours=(time(23), time(8)), release_check_at=when)
    out.chat.stand.cfg = out.chat.bot.cfg = cfg
    out.chat.stand.now = datetime(2027, 1, day, hour, minute, tzinfo=ZoneInfo(cfg.timezone)).timestamp()
    out.card.cfg = cfg


@pytest.mark.parametrize(("hour", "minute"), [(23, 30), (22, 58), (3, 0)])
async def test_a_look_caught_up_in_quiet_hours_or_just_before_is_told_when_they_end(out, hour, minute):
    at(out, hour, minute)
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    sent = len(out.chat.texts())
    await held(out)
    assert (out.asked, len(out.chat.texts())) == ([], sent)
    at(out, 8, 0, day=3)
    await out.loop()
    assert last(out) == out.text("release_new", news=WORDS)


async def held(out):
    """The loop turns for a while, and the card is still held."""
    stop = asyncio.Event()
    task = asyncio.create_task(out.card.run(stop))
    await asyncio.sleep(0.1)
    stop.set()
    await task
    await out.chat.stand.settle()
    assert out.card.found is not None


async def test_a_look_that_is_set_into_the_quiet_hours_is_told_then(out):
    at(out, 23, 30, look="23:30")
    await out.look()
    assert last(out) == out.text("release_new", news=WORDS)


async def test_a_card_whose_words_came_after_the_quiet_hours_began_is_held(out):
    """GitHub took its time too."""
    at(out, 22, 56)
    out.gate = asyncio.Event()
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    sent, stop = len(out.chat.texts()), asyncio.Event()
    loop = asyncio.create_task(out.card.run(stop))
    await wait_until(lambda: out.units())
    at(out, 23, 0)
    out.gate.set()
    await wait_until(lambda: out.units()[0][0] in ("written", "failed"))
    await asyncio.sleep(0.05)
    await out.chat.stand.settle()
    assert len(out.chat.texts()) == sent
    at(out, 8, 0, day=3)
    await wait_until(lambda: out.card.found is None)
    stop.set()
    await loop
    await out.chat.stand.settle()
    assert len(out.chat.texts()) == sent + 1


async def test_no_card_comes_while_an_upgrade_runs(out):
    """The owner pressed the card of the version before it."""
    busy = [True]
    out.card.busy = lambda: busy[0]
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    sent = len(out.chat.texts())
    await held(out)
    assert (out.asked, len(out.chat.texts())) == ([], sent)
    busy[0] = False
    await out.loop()
    assert last(out) == out.text("release_new", news=WORDS)


# ---- the owner's own look --------------------------------------------------------------------------------------------
async def test_who_pressed_gets_the_same_card_at_any_hour(out):
    at(out, 23, 30)
    await out.chat.press(out.chat.tg.sent[0], CHECK)
    assert out.chat.texts()[1:] == [out.text("release_new", news=WORDS)]
    assert f"offered:{V}" in out.marks()


async def pressed(out):
    """The press, not waited for."""
    item = out.chat.tg.sent[0]
    rows = item["params"]["reply_markup"]["inline_keyboard"]
    data = next(button["callback_data"] for row in rows for button in row if button["text"] == CHECK)
    out.chat.tg.press(OWNER, item["message"], data)
    await out.chat.stand.deliver()


async def test_when_the_words_take_longer_she_says_at_once_that_she_is_looking(out, monkeypatch):
    monkeypatch.setattr(releasecard, "SLOW_SECONDS", 0.05)
    out.gate = asyncio.Event()
    await pressed(out)
    looking = out.chat.say("release_looking", version=V)
    await wait_until(lambda: out.conn.execute("SELECT 1 FROM outbound WHERE payload LIKE '%moment%'").fetchone())
    out.gate.set()
    await out.chat.answered()
    assert out.chat.texts()[1:] == [looking, out.text("release_new", news=WORDS)]


async def test_who_waits_gets_the_card_after_a_minute_and_the_late_words_at_the_next_press(out, monkeypatch):
    speaks(out, "ru")
    monkeypatch.setattr(releasecard, "ASKED_SECONDS", 0.1)
    out.gate = asyncio.Event()
    await pressed(out)
    await out.chat.answered()
    assert last(out) == out.text("release_unsaid")
    out.gate.set()
    await wait_until(lambda: out.units()[0][0] == "written")
    out.chat.later()
    await out.chat.press(out.chat.tg.sent[0], CHECK)
    assert last(out) == out.text("release_new", news=WORDS)
    assert len(out.units()) == 1


async def test_a_second_press_costs_no_second_turn(out):
    for _ in range(2):
        out.chat.later()
        await out.chat.press(out.chat.tg.sent[0], CHECK)
    assert out.chat.texts()[1:] == [out.text("release_new", news=WORDS)] * 2
    assert len(out.units()) == 1


async def test_words_that_failed_are_asked_for_again_at_the_next_press(out):
    speaks(out, "ru")
    out.writes = None
    await out.chat.press(out.chat.tg.sent[0], CHECK)
    out.writes = (WORDS, ["n1"])
    out.chat.later()
    await out.chat.press(out.chat.tg.sent[0], CHECK)
    assert last(out) == out.text("release_new", news=WORDS)


async def test_a_press_takes_the_place_of_the_daily_card_that_waits(out):
    at(out, 23, 30)
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    await out.chat.press(out.chat.tg.sent[0], CHECK)
    assert out.card.found is None
    assert out.chat.texts()[1:] == [out.text("release_new", news=WORDS)]


async def test_a_press_while_the_daily_card_is_worded_brings_one_card_and_one_turn(out):
    out.gate = asyncio.Event()
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    stop = asyncio.Event()
    loop = asyncio.create_task(out.card.run(stop))
    await wait_until(lambda: out.units())
    await pressed(out)
    await asyncio.sleep(0.05)
    out.gate.set()
    await out.chat.answered()
    await asyncio.sleep(0.05)
    stop.set()
    await loop
    await out.chat.stand.settle()
    assert out.chat.texts()[1:] == [out.text("release_new", news=WORDS)]
    assert len(out.units()) == 1


@pytest.mark.parametrize("offer", [lambda *_, **__: 1 / 0, lambda *_, **__: False])
async def test_a_press_that_could_not_be_answered_leaves_the_daily_card(out, monkeypatch, offer):
    at(out, 23, 30)
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    sent = len(out.chat.texts())
    with monkeypatch.context() as broken:
        broken.setattr(out.chat.bot, "offer_release", offer)
        await out.chat.press(out.chat.tg.sent[0], CHECK)
    assert len(out.chat.texts()) == sent
    at(out, 8, 0, day=3)
    await out.loop()
    assert out.chat.texts()[sent:] == [out.text("release_new", news=WORDS)]


async def test_an_upgrade_that_began_meanwhile_is_said(out):
    out.gate = asyncio.Event()
    await pressed(out)
    await wait_until(lambda: out.units())
    out.chat.bot._started_at = out.chat.bot.mono()  # the press on an older card
    await asyncio.wait_for(out.chat.answered(), 3)  # not when the words are there, or a minute later
    assert out.chat.texts()[1:] == [out.chat.say("upgrade_running")]


async def test_a_newer_version_found_while_one_is_worded_takes_its_place(out):
    """The daily card of the one is worded when the owner asks, and GitHub has the next one by then."""
    out.gate = asyncio.Event()
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    stop = asyncio.Event()
    loop = asyncio.create_task(out.card.run(stop))
    await wait_until(lambda: out.units())
    older = [row[0] for row in out.conn.execute("SELECT id FROM news_unit")]
    newest = releases.Release("99.0.1", "https://example.com/newest")
    out.get_of["99.0.1"] = out.files
    out.chat.bot.latest = lambda: newest
    out.chat.stand.now += 1
    await pressed(out)
    await wait_until(lambda: len(out.units()) == 2)
    assert [out.conn.execute("SELECT state FROM news_unit WHERE id = ?", (n,)).fetchone()[0] for n in older] == [
        "failed"
    ]
    out.gate.set()
    await out.chat.answered()
    assert not loop.done()  # it goes on looking
    stop.set()
    await loop
    await out.chat.stand.settle()
    news = out.chat.say("release_new", news=WORDS, url=newest.url)
    assert out.chat.texts()[1:] == [out.chat.say("release_card", version="99.0.1", news=news)]


async def test_who_waits_for_a_version_that_another_look_replaced_still_gets_a_card(out):
    speaks(out, "ru")
    out.gate = asyncio.Event()
    asked = asyncio.create_task(out.card.asked(NEWER, lambda: None))
    await wait_until(lambda: out.units())
    out.card._words(releases.Release("99.0.1", "https://example.com/newest"))
    assert (await asked).text == out.text("release_unsaid")


async def test_when_core_stops_nothing_is_worded_any_more(out):
    out.gate = asyncio.Event()
    await out.chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    await out.loop(until=lambda: out.units())
    assert [state for state, _ in out.units()] == ["failed"]


# ---- after the press -------------------------------------------------------------------------------------------------
async def test_a_press_on_a_card_that_told_the_news_is_kept(out):
    await out.look()
    await out.chat.press(out.chat.tg.sent[-1], out.chat.say("upgrade_button"))
    assert out.chat.started == [V]
    assert f"read:{V}" in out.marks()


async def test_a_press_on_a_card_without_them_is_not(out):
    speaks(out, "ru")
    out.writes = None
    await out.look()
    await out.chat.press(out.chat.tg.sent[-1], out.chat.say("upgrade_button"))
    assert f"read:{V}" not in out.marks()
