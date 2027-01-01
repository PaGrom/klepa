"""The button "Check for updates" in the service chat (#1293): the owner's press looks for a newer release at once."""

import asyncio
import dataclasses
import os
import threading
from datetime import time

import pytest

from helpers import MEMBER, OWNER, wait_until
from klepa_core import __version__, servicebot, upgrade_job
from klepa_core.app import acquire_lock
from klepa_core.config import ConfigError
from klepa_core.host.supervisor import GatewayState
from klepa_core.releases import Release
from klepa_core.servicebot import BUTTON_TTL_SECONDS, SAME_ASK_SECONDS, STARTING_HELD_SECONDS
from klepa_core.upgrade import LOCK_NAME
from test_status_card import stand  # noqa: F401

NEWER = Release("99.0.0", "https://github.com/PaGrom/klepa/releases/tag/v99.0.0")
CHECK = "Check for updates"


class Chat:
    """The owner's service chat, with a GitHub that names `release`."""

    def __init__(self, stand):  # noqa: F811
        self.stand, self.tg, self.looks, self.started = stand, stand.tg, 0, []
        self.release = NEWER
        self.again()

    @property
    def bot(self):
        return self.stand.bot

    def again(self):
        """Core starts again, with what the app gives its service bot."""
        self.stand.again()
        self.bot.on_upgrade = self.started.append
        self.bot.latest = self.latest
        self.bot.mono = lambda: self.stand.now

    def latest(self):
        self.looks += 1
        if isinstance(self.release, Exception):
            raise self.release
        return self.release

    def say(self, key, **fields):
        return self.stand.cfg.locale.service_text(key, **fields)

    def texts(self):
        return [item["params"].get("text") for item in self.tg.sent]

    def labels(self, params):
        return [[button["text"] for button in row] for row in params["reply_markup"]["inline_keyboard"]]

    async def press(self, item, label, who=OWNER):
        rows = item["params"]["reply_markup"]["inline_keyboard"]
        data = next(button["callback_data"] for row in rows for button in row if button["text"] == label)
        self.tg.press(who, item["message"], data)
        await self.stand.deliver()
        await self.answered()

    async def answered(self):
        if self.bot.asking is not None:
            await self.bot.asking
        await self.stand.settle()

    def later(self):
        self.stand.now += SAME_ASK_SECONDS + 1


@pytest.fixture
async def chat(stand):  # noqa: F811
    chat = Chat(stand)
    await stand.morning("2027-01-01")
    return chat


def offer(chat):
    return chat.say("release_offer", version=NEWER.version, url=NEWER.url)


async def test_the_button_stands_in_a_row_of_its_own_under_the_status(chat):
    assert chat.labels(chat.tg.sent[0]["params"]) == [["Status"], [CHECK]]


async def test_a_newer_release_is_offered_at_once(chat):
    await chat.press(chat.tg.sent[0], CHECK)
    _, answer = chat.tg.sent
    assert answer["params"]["text"] == offer(chat)
    assert chat.labels(answer["params"]) == [[chat.say("upgrade_button"), chat.say("upgrade_later_button")]]
    assert chat.started == []  # the button itself installs nothing
    await chat.press(answer, chat.say("upgrade_button"))
    assert chat.started == [NEWER.version]


async def test_a_release_put_off_is_offered_again_as_often_as_asked_and_never_by_the_daily_look(chat):
    await chat.bot.check_releases("2027-01-01", latest=lambda: NEWER)
    await chat.stand.settle()
    await chat.press(chat.tg.sent[-1], chat.say("upgrade_later_button"))
    for _ in range(2):
        chat.later()
        await chat.press(chat.tg.sent[0], CHECK)
        assert chat.texts()[-1] == offer(chat)
    assert chat.texts().count(offer(chat)) == 3
    await chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    await chat.stand.settle()
    assert chat.texts().count(offer(chat)) == 3


async def test_what_was_offered_when_asked_is_not_offered_again_by_the_daily_look(chat):
    await chat.press(chat.tg.sent[0], CHECK)
    await chat.bot.check_releases("2027-01-02", latest=lambda: NEWER)
    await chat.stand.settle()
    assert chat.texts().count(offer(chat)) == 1


@pytest.mark.parametrize("release", [None, Release(__version__, "u"), Release("0.0.1", "u")])
async def test_with_nothing_newer_one_line_names_the_installed_version(chat, release):
    chat.release = release
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[1:] == [chat.say("updates_none", version=__version__)]


@pytest.mark.parametrize(("at", "key"), [("10:30", "updates_unknown"), (None, "updates_unknown_no_daily")])
async def test_github_out_of_reach_is_one_line_and_the_next_press_looks_again(chat, at, key):
    chat.bot.cfg = chat.stand.cfg = _with_daily_look(chat.stand.cfg, at)
    chat.release = OSError("no network")
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[1:] == [chat.say(key)]
    chat.release = NEWER
    chat.later()
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[-1] == offer(chat)


def _with_daily_look(cfg, at):
    return dataclasses.replace(cfg, release_check_at=None if at is None else time.fromisoformat(at))


async def test_a_github_that_never_answers_is_given_up(chat, monkeypatch):
    monkeypatch.setattr(servicebot, "ASKED_LOOK_SECONDS", 0.05)
    go = threading.Event()
    chat.bot.latest = lambda: go.wait(10)
    try:
        await chat.press(chat.tg.sent[0], CHECK)
    finally:
        go.set()
    assert chat.texts()[1:] == [chat.say("updates_unknown_no_daily")]  # the stand has no daily look


async def test_several_presses_are_one_look_and_one_answer_and_hold_up_no_other_button(chat):
    go = threading.Event()

    def slow():
        go.wait(10)
        return chat.latest()

    chat.bot.latest = slow
    card = chat.tg.sent[0]
    rows = card["params"]["reply_markup"]["inline_keyboard"]
    try:
        for _ in range(3):
            chat.tg.press(OWNER, card["message"], rows[1][0]["callback_data"])
        chat.tg.press(OWNER, card["message"], rows[0][0]["callback_data"])
        await asyncio.wait_for(chat.stand.deliver(), 5)
        assert len(chat.tg.edited) == 1  # Status answered while GitHub is still asked
    finally:
        go.set()
    await chat.answered()
    await chat.press({**card, "params": chat.tg.edited[-1]}, CHECK)  # right after the answer: the same ask
    assert chat.looks == 1
    assert chat.texts()[1:] == [offer(chat)]


async def test_a_press_that_comes_twice_from_telegram_is_answered_once(chat):
    card = chat.tg.sent[0]
    chat.tg.press(OWNER, card["message"], card["params"]["reply_markup"]["inline_keyboard"][1][0]["callback_data"])
    [update] = await chat.stand.api.get_updates(None, 0)
    for _ in range(2):  # Core stopped before it was settled
        await chat.bot.handle(update)
        await chat.answered()
        chat.again()
    assert chat.texts()[1:] == [offer(chat)]
    assert chat.looks == 1


async def test_a_running_upgrade_is_said_and_nothing_is_looked_for(chat):
    lock = acquire_lock(chat.stand.cfg.data_dir / LOCK_NAME)
    try:
        await chat.press(chat.tg.sent[0], CHECK)
    finally:
        os.close(lock)
    assert chat.texts()[1:] == [chat.say("upgrade_running")]
    assert chat.looks == 0


async def test_an_upgrade_just_started_counts_as_running_before_its_job_has_the_lock(chat):
    """The job needs seconds until it holds the lock: an offer made then would start a second one."""
    await chat.press(chat.tg.sent[0], CHECK)
    await chat.press(chat.tg.sent[-1], chat.say("upgrade_button"))
    chat.later()
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[-1] == chat.say("upgrade_running")
    chat.bot.offer_release(Release("99.0.1", "u"))  # the daily look finds one that very moment
    await chat.stand.settle()
    await chat.press(chat.tg.sent[-1], chat.say("upgrade_button"))
    assert chat.texts()[-1] == chat.say("upgrade_running")
    assert chat.started == [NEWER.version]
    chat.stand.now += STARTING_HELD_SECONDS + 1  # that job ended and said why: the owner may try again
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[-1] == offer(chat)


async def test_an_upgrade_pressed_while_github_is_asked_brings_no_new_offer(chat):
    chat.bot.offer_release(NEWER)
    await chat.stand.settle()
    older = chat.tg.sent[-1]
    go = threading.Event()
    chat.bot.latest = lambda: go.wait(10) and NEWER
    card = chat.tg.sent[0]
    try:
        chat.tg.press(OWNER, card["message"], card["params"]["reply_markup"]["inline_keyboard"][1][0]["callback_data"])
        rows = older["params"]["reply_markup"]["inline_keyboard"]
        chat.tg.press(OWNER, older["message"], rows[0][0]["callback_data"])
        await chat.stand.deliver()
    finally:
        go.set()
    await chat.answered()
    assert chat.started == [NEWER.version]
    assert chat.texts().count(offer(chat)) == 1
    assert chat.texts()[-1] == chat.say("upgrade_running")


@pytest.mark.parametrize("error", [ConfigError("no file"), OSError("launchctl")])
async def test_after_a_job_that_did_not_start_the_button_offers_again(chat, error):
    def broken(version):
        raise error

    await chat.press(chat.tg.sent[0], CHECK)
    chat.bot.on_upgrade = broken
    await chat.press(chat.tg.sent[-1], chat.say("upgrade_button"))
    chat.later()
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[-1] == offer(chat)


async def test_two_live_offers_start_one_job(chat):
    for _ in range(2):
        await chat.press(chat.tg.sent[0], CHECK)
        chat.later()
    _, one, two = chat.tg.sent
    await chat.press(two, chat.say("upgrade_button"))
    chat.stand.now += STARTING_HELD_SECONDS + 1
    await chat.press(one, chat.say("upgrade_button"))
    assert chat.started == [NEWER.version]


async def test_only_the_owner_can_press_it(chat):
    await chat.press(chat.tg.sent[0], CHECK, who=MEMBER)
    assert (chat.looks, len(chat.tg.sent)) == (0, 1)


async def test_under_an_ordinary_message_the_button_works_more_than_once(chat):
    chat.tg.add_text(OWNER, "hello")
    await chat.stand.deliver()
    answer = chat.tg.sent[-1]
    for _ in range(2):
        await chat.press(answer, CHECK)
        chat.later()
    assert chat.looks == 2
    assert chat.tg.unbuttoned == []


async def test_an_old_button_on_the_card_shows_the_status(chat):
    chat.stand.now += BUTTON_TTL_SECONDS + 1
    await chat.press(chat.tg.sent[0], CHECK)
    assert (chat.looks, len(chat.tg.sent), len(chat.tg.edited)) == (0, 1, 1)


async def test_a_paused_klepa_looks_too_and_stays_paused(chat):
    class Paused:
        gave_up, paused, state = False, True, GatewayState.RUNNING

        def describe(self):
            return None

    chat.bot.supervisor = Paused()
    await chat.stand.morning("2027-01-02")
    edit = chat.tg.edited[-1]
    assert chat.labels(edit) == [["Status", "Resume"], [CHECK]]
    await chat.press({**chat.tg.sent[0], "params": edit}, CHECK)
    assert chat.texts()[-1] == offer(chat)
    assert chat.bot.supervisor.paused


async def test_in_the_hold_of_a_restore_there_is_no_such_button(chat):
    chat.bot.on_restore_done = lambda: None
    await chat.bot.send_status("s1")
    await chat.stand.outbox.send_due()
    assert chat.labels(chat.tg.sent[-1]["params"]) == [["Status", chat.say("restore_done_button")]]


@pytest.mark.parametrize("channel", [False, True])
async def test_an_older_button_pressed_in_the_hold_no_longer_works(chat, channel):
    chat.tg.add_text(OWNER, "hello")
    await chat.stand.deliver()
    older = chat.tg.sent[-1]
    chat.bot.on_restore_done, chat.bot.on_upgrade, chat.bot.channel = (lambda: None), None, channel
    await chat.press(older, CHECK)
    assert chat.looks == 0
    expired = chat.say("button_expired")
    assert (chat.texts()[-1] if channel else chat.tg.answered[-1]["text"]) == expired


async def test_a_clock_set_back_after_the_press_starts_no_second_job(chat):
    mono = [1000.0]
    chat.bot.mono = lambda: mono[0]
    await chat.press(chat.tg.sent[0], CHECK)
    await chat.press(chat.tg.sent[-1], chat.say("upgrade_button"))
    chat.stand.now -= 3600
    mono[0] += SAME_ASK_SECONDS + 1
    await chat.press(chat.tg.sent[0], CHECK)
    assert chat.texts()[-1] != offer(chat)
    assert chat.texts().count(offer(chat)) == 1


async def test_the_pinned_card_of_an_older_klepa_gets_the_button_by_itself(stand):  # noqa: F811
    await stand.morning("2027-01-01")  # no upgrade can be started: no button, as before this version
    chat = Chat(stand)
    assert chat.labels(chat.tg.sent[0]["params"]) == [["Status"]]
    await stand.settle()
    assert chat.labels(chat.tg.edited[-1]) == [["Status"], [CHECK]]
    await stand.settle()
    assert (len(chat.tg.sent), len(chat.tg.edited), len(stand.pins)) == (1, 1, 1)


async def test_an_answer_that_cannot_be_made_is_logged_and_the_next_press_works(chat, monkeypatch):
    monkeypatch.setattr(upgrade_job, "running", lambda cfg: 1 / 0)
    await chat.press(chat.tg.sent[0], CHECK)
    assert "updates_not_told" in [row[0] for row in chat.stand.conn.execute("SELECT kind FROM event_log")]
    monkeypatch.undo()
    chat.later()
    await chat.press(chat.tg.sent[0], CHECK)
    await wait_until(lambda: chat.texts()[-1] == offer(chat))
