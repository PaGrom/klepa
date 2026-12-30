"""Web search is set up in the service chat (#1238): the key goes from the owner to Core alone, and Core restarts by
itself when nobody talks."""

import asyncio
import dataclasses
import json
import stat
import time

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from channelcore import ChannelCore
from helpers import MEMBER, OWNER, free_ports, query, sent_texts, topic_table
from klepa_core import searchsetup
from klepa_core.config import load_config, set_web_search
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.websearch import MONTH_DAYS
from klepa_core.searchsetup import ASKED, TELL, TRYING, SearchSetup, forget, key_in
from klepa_core.telegram.client import BadRequest
from klepa_core.topics import Topics
from test_acceptance_stage1b import channel_service_cfg
from test_channel_intake import facts, intake  # noqa: F401  the fixture
from test_module_desk import Stand
from test_restore_hold import until

pytestmark = pytest.mark.usefixtures("core_db")

KEY = "BSAmade-up_key0123456789abcdef"  # nobody's
NEW = "bsk_live_madeupkey9876543210zyx"
OTHER = "some0other1service2token3abcd"


class Setup(Stand):
    """The desk's stand with the setup of web search, and Brave's answers made up."""

    def __init__(self, *args):
        super().__init__(*args)
        self.outcome, self.tried, self.deleted, self.quiet = "ok", [], [], True
        self.gate = None  # an event the trial waits for
        self.cannot_delete = None
        self.running = True
        self.upgrading = False
        self.tab, self.one_chat = 77, False
        self.waits = False  # a message without an answer
        self.family = Outbox(self.conn, None, self.events)
        self.start()

    def start(self):
        """Core starts: what the config says now is what the gateway was started with."""
        self.stop = asyncio.Event()
        self.cfg = dataclasses.replace(load_config(self.cfg.source), host=self.cfg.host)
        self.bot.cfg = self.cfg
        self.searchers = set(self.cfg.searchers)
        self.mono = 1000.0
        desk = self.desk = self.new_desk()
        self.setup = SearchSetup(
            self.cfg,
            self.conn,
            self.bot,
            self.events,
            self.searchers,
            stop=self.stop,
            attempt=self.attempt,
            delete=self.delete,
            family=self.family,
            family_delete=self.delete,
            over=desk.over_with_search,
            running=lambda: self.running,
            quiet=lambda waiting: self.quiet and not (waiting and self.waits),
            upgrading=lambda: self.upgrading,
            tab=lambda: self.tab,
            one_chat=lambda: self.one_chat,
            clock=lambda: self.now,
            mono=lambda: self.mono,
        )
        desk.searchers = self.setup.wanted
        self.bot.on_search, self.bot.on_text = self.setup.pressed, self.setup.message
        self.bot.waits_for = self.setup.waits_for
        self.bot.on_modules = desk.list_pressed

    async def attempt(self, key):
        self.tried.append(key)
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    async def delete(self, chat, message_id):
        if self.cannot_delete is not None:
            raise self.cannot_delete
        self.deleted.append((chat, message_id))

    def say(self, key, **fields):
        return self.cfg.locale.service_text(f"web_search_{key}", **fields)

    async def do(self, what):
        """A press on a button, as the service bot hands it over."""
        text, rows = await self.setup.pressed(f"search:{what}")
        return text, {label: action.removeprefix("search:") for row in rows for label, action in row}

    def message(self, text, number=50, at=None):
        return {
            "message_id": number,
            "chat": {"id": OWNER, "type": "private"},
            "from": {"id": OWNER},
            "date": int(self.now if at is None else at),
            "text": text,
        }

    async def send(self, text, number=50, at=None):
        """A message to the service bot; what was said since."""
        before = len(self.sent())
        await self.bot.handle({"message": self.message(text, number, at)})
        await self.setup.settle()
        return [item["text"] for _, item in self.sent()[before:]]

    def marks(self):
        wanted = (ASKED, TRYING, TELL)
        rows = self.conn.execute("SELECT class FROM alert_state WHERE class IN (?, ?, ?)", wanted)
        return {row["class"] for row in rows}

    def key(self):
        path = self.cfg.brave_key_path
        return path.read_text() if path.exists() else None

    def people(self):
        return load_config(self.cfg.source).web_search

    def everything(self):
        """All that Core has written down."""
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        files = [path for path in self.cfg.data_dir.rglob("*") if path.is_file() and path != self.cfg.brave_key_path]
        return b"".join(path.read_bytes() for path in files)


@pytest.fixture
def one(core_db, tmp_path, service_api):
    cfg, conn, journal = core_db
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    from types import SimpleNamespace

    cfg = dataclasses.replace(cfg, host=SimpleNamespace(provider="anthropic", egress_allow=()))
    return Setup(cfg, conn, tmp_path, service_api, journal)


def store(one, key=KEY, people=()):
    """As an earlier Core left it, or the command at the Mac."""
    one.cfg.keys_dir.mkdir(parents=True, exist_ok=True)
    one.cfg.brave_key_path.write_text(key)
    set_web_search(one.cfg.source, list(people))
    one.start()


# ---- the shape -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "found"),
    [
        (KEY, ("alone", KEY)),
        (f"  {NEW}\n", ("alone", NEW)),
        (f"\u200b{KEY}\ufeff", ("alone", KEY)),
        (f"here it is: {KEY}", ("among", KEY)),
        (f"{KEY}\nthat is it", ("among", KEY)),
        (f'"{KEY}"', ("among", KEY)),
        (f"/start {KEY}", None),  # a bind code has the same letters
        ("abcd efgh ijkl mnop", None),  # an app password
        ("abcdefghijklmnopqrstuvwxyz", None),
        ("123456789012345678901234567890", None),
        ("a1" * 9, None),
        ("a1" * 101, None),
        ("a.member.of.the.family@example.org", None),
        ("what is the weather", None),
        ("", None),
    ],
)
def test_what_looks_like_a_key(text, found):
    assert key_in(text) == found


# ---- the card --------------------------------------------------------------------------------------------------------
async def test_the_list_of_modules_has_it_and_its_card_offers_to_connect(one):
    text, rows = await one.desk.list_pressed("modules:")
    assert one.cfg.locale.service_text("module_web_search_title") in text
    assert one.cfg.locale.service_text("module_does_web_search") in text
    assert "Off for everyone" in text
    [[(label, action)]] = [row for row in rows if row[0][1].startswith("search:")]
    assert (label, action) == ("About: Web search", "search:card")
    text, buttons = await one.do("card")
    assert text == one.say("card", month=1000)
    assert str(MONTH_DAYS) in text
    assert list(buttons.values()) == ["connect"]


async def test_the_button_of_the_card_is_not_spent_and_the_others_are(one, service_tg, service_api):
    from test_modules_card import pressed

    await one.bot.send_status("s1")
    await pressed(one, service_tg, service_api, "Modules")
    for _ in range(2):
        await pressed(one, service_tg, service_api, "About: Web search")
        assert list(one.buttons()) == ["Connect"]
    await pressed(one, service_tg, service_api, "Connect")
    assert one.marks() == {ASKED}
    assert one.last() == one.say("steps", word=one.cfg.locale.cancel_words[0])
    assert "web-search key --config" in one.last()


async def test_with_a_key_the_card_shows_who_has_it(one):
    store(one, people=["member"])
    text, buttons = await one.do("card")
    assert "Owner: off" in text
    assert "Member: on" in text
    assert list(buttons.values()) == ["on:owner", "off:member", "connect"]
    assert "On for: Member" in (await one.desk.list_pressed("modules:"))[0]


# ---- the key, where it is waited for ---------------------------------------------------------------------------------
async def test_a_key_that_works_is_stored_and_the_person_chooses_who_gets_search(one):
    await one.do("connect")
    said = await one.send(KEY)
    assert one.tried == [KEY]
    assert one.deleted == [(OWNER, 50)]
    assert one.key() == KEY
    assert stat.S_IMODE(one.cfg.brave_key_path.stat().st_mode) == 0o600
    assert said[0] == one.say("key_taken")
    assert said[1].startswith(one.say("key_works"))
    assert "Member: off" in said[1]
    assert set(one.buttons()) == {"Turn on: Owner", "Turn on: Member", "New key"}
    assert one.marks() == set()
    assert not one.stop.is_set()


@pytest.mark.parametrize("outcome", ["unknown", "refused", "failed", RuntimeError(KEY)])
async def test_a_key_that_does_not_work_is_not_stored_and_is_waited_for_anew(one, caplog, outcome):
    store(one, NEW, ["member"])
    await one.do("connect")
    one.now += 10_000
    one.outcome = outcome
    said = await one.send(KEY)
    word = one.cfg.locale.cancel_words[0]
    assert said[1] == one.say(f"key_{outcome if isinstance(outcome, str) else 'failed'}", word=word)
    assert one.key() == NEW
    assert one.marks() == {ASKED}
    assert KEY not in caplog.text
    one.now += 10_000  # the three hours began anew
    one.outcome = "ok"
    assert len(await one.send(KEY, 51)) == 2
    assert one.key() == KEY


async def test_a_key_that_cannot_be_written_is_said_so(one, monkeypatch):
    def full(*_):
        raise OSError(KEY)

    monkeypatch.setattr("klepa_core.searchsetup.write_private", full)
    await one.do("connect")
    said = await one.send(KEY)
    assert said[1] == one.say("key_failed", word=one.cfg.locale.cancel_words[0])
    assert one.marks() == {ASKED}


async def test_where_the_message_cannot_be_deleted_she_does_not_say_she_did(one):
    one.cannot_delete = BadRequest("deleteMessage", 400, "message can't be deleted")
    delete_it = one.cfg.locale.text("link_delete_it")
    asked = await one.send(OTHER, 49)
    assert asked == [f"{one.say('key_unasked_left')}\n\n{delete_it}"]
    await one.do("connect")
    assert (await one.send(f"key: {KEY}", 48)) == [f"{one.say('key_among_left')}\n\n{delete_it}"]
    assert (await one.send(KEY))[0] == f"{one.say('key_taken_left')}\n\n{delete_it}"
    one.cannot_delete = BadRequest("deleteMessage", 400, "message to delete not found")  # the owner was quicker
    assert (await one.send(OTHER, 52))[0] == one.say("key_unasked")


async def test_a_key_among_other_words_is_deleted_and_not_tried(one):
    await one.do("connect")
    assert await one.send(f"my key: {KEY}") == [one.say("key_among")]
    assert one.deleted == [(OWNER, 50)]
    assert one.tried == []
    assert one.marks() == {ASKED}


@pytest.mark.parametrize("text", [KEY, OTHER, f"it is {OTHER}"])
async def test_a_key_nobody_waits_for_is_deleted_and_goes_nowhere(one, text):
    assert await one.send(text) == [one.say("key_unasked")]
    await one.do("connect")
    late = one.now + 3 * 3600 + 5
    assert await one.send(text, 51, at=late) == [one.say("key_unasked")]
    assert await one.send(text, 52, at=one.now - 60) == [one.say("key_unasked")]  # sent before the press
    assert one.tried == []
    assert one.key() is None
    assert one.deleted == [(OWNER, 50), (OWNER, 51), (OWNER, 52)]


async def test_one_sent_in_time_and_brought_late_is_taken(one):
    await one.do("connect")
    sent = one.now + 60
    one.now += 5 * 3600
    await one.send(KEY, at=sent)
    assert one.key() == KEY


async def test_the_cancel_word_ends_the_wait(one):
    word = one.cfg.locale.cancel_words[0]
    assert await one.send(word, 40) == [one.cfg.locale.service_text("not_yet")]  # nothing to leave
    await one.do("connect")
    assert await one.send(f"{word.upper()}.", 41) == [one.say("stopped")]
    assert one.marks() == set()
    assert await one.send(KEY, 42) == [one.say("key_unasked")]
    store(one)
    await one.do("connect")
    assert await one.send(word, 43) == [one.say("key_kept")]


async def test_a_wait_left_while_the_key_is_tried_stores_nothing(one):
    await one.do("connect")
    one.gate = asyncio.Event()
    await one.bot.handle({"message": one.message(KEY)})
    await asyncio.sleep(0)
    await one.bot.handle({"message": one.message(one.cfg.locale.cancel_words[0], 51)})
    one.gate.set()
    await one.setup.settle()
    assert one.key() is None
    assert one.marks() == set()
    assert one.last() == one.say("stopped")


async def test_any_other_text_is_told_what_is_waited_for_and_stays(one):
    await one.do("connect")
    word = one.cfg.locale.cancel_words[0]
    assert await one.send("where do I click?") == [one.say("key_wait", word=word)]
    photo = one.message("", 51) | {"photo": [{"file_id": "x"}]}
    del photo["text"]
    await one.bot.handle({"message": photo})
    assert one.last() == one.say("key_wait", word=word)
    assert one.deleted == []
    before = len(one.sent())
    await one.send("/status", 52)
    assert "key" not in one.sent()[before][1]["text"].lower()
    one.now += 4 * 3600
    assert await one.send("hello", 53) == [one.cfg.locale.service_text("not_yet")]


async def test_a_caption_that_is_the_key_is_taken(one):
    await one.do("connect")
    picture = one.message("", 51) | {"photo": [{"file_id": "x"}], "caption": KEY}
    del picture["text"]
    await one.bot.handle({"message": picture})
    await one.setup.settle()
    assert one.key() == KEY


async def test_a_stranger_sets_up_nothing(one):
    await one.do("connect")
    message = one.message(KEY) | {"from": {"id": MEMBER}, "chat": {"id": MEMBER, "type": "private"}}
    await one.bot.handle({"message": message})
    await one.setup.settle()
    assert one.tried == one.deleted == []


async def test_the_key_is_written_nowhere_but_in_its_file(one, caplog):
    await one.do("connect")
    for number, text in enumerate([KEY, NEW, f"and {OTHER}"]):
        await one.send(text, 60 + number)
    kept = one.everything()
    for secret in (KEY, NEW, OTHER):
        assert secret.encode() not in kept
        assert secret not in caplog.text


async def test_a_stop_while_the_key_is_tried_asks_for_it_again(one):
    await one.do("connect")
    one.gate = asyncio.Event()
    await one.bot.handle({"message": one.message(KEY)})
    assert one.marks() == {ASKED, TRYING}
    await asyncio.sleep(0)
    one.setup.drop()
    one.now += 60
    one.start()
    one.setup.resume()
    assert one.last() == one.say("key_failed", word=one.cfg.locale.cancel_words[0])
    assert one.marks() == {ASKED}
    count = len(one.sent())
    one.start()
    one.setup.resume()
    assert len(one.sent()) == count
    one.gate = None
    await one.send(KEY, 70)  # a wait outlives the start
    assert one.key() == KEY


async def test_a_restores_hold_ends_every_wait(one):
    store(one, people=["member"])
    await one.do("connect")
    await one.do("on:owner")
    assert one.marks() == {ASKED, TELL}
    forget(one.conn)
    assert one.marks() == set()


# ---- one bot: the System tab, and the owner's own chat --------------------------------------------------------------
@pytest.fixture
def tabs(one, intake):  # noqa: F811
    channel, _, _, gatekeeper = intake
    topic_table(gatekeeper.journal.conn, (OWNER, "service", 77), (OWNER, "chat", 5))
    served = []

    async def service(update):
        served.append(update)

    gatekeeper.service = service
    gatekeeper.topics = Topics(gatekeeper.journal.conn, None, {}, {OWNER}, EventLog(one.conn))
    channel.claim_key = one.setup.claim
    one.now = time.time()
    return channel, gatekeeper, served


def to(one, text, *, thread="77", message_id=10, **more):
    sent = facts(text, sender=OWNER, message_id=message_id, thread_id=thread, update_id=str(9000 + message_id))
    return sent | {"date": int(one.now * 1000)} | more


async def test_the_system_tab_takes_the_key_before_the_journal(one, tabs, tmp_path):
    channel, gatekeeper, served = tabs
    await one.do("connect")
    given = to(one, KEY)
    assert await channel.dispatch(given) is True
    assert channel.secret_taken(given)
    await one.setup.settle()
    assert one.key() == KEY
    assert served == []
    assert gatekeeper.journal.get(9010) is None
    assert await channel.dispatch(given) is True  # OpenClaw brings it again, or the peek looks again
    await one.setup.settle()
    assert one.tried == [KEY]
    assert KEY.encode() not in one.everything()


async def test_formatting_does_not_hide_a_key(one, tabs):
    channel, _, _ = tabs
    await one.do("connect")
    await channel.dispatch(to(one, f"`{KEY}`"))
    await one.setup.settle()
    assert one.key() == KEY


async def test_what_is_no_key_goes_its_way_in_the_system_tab(one, tabs):
    channel, gatekeeper, served = tabs
    await one.do("connect")
    given = to(one, "where do I click?")
    assert await channel.dispatch(given) is True
    assert not channel.secret_taken(given)
    assert gatekeeper.journal.get(9010) is not None
    await asyncio.sleep(0.05)
    assert len(served) == 1


async def test_the_cancel_word_in_the_system_tab_is_taken_once(one, tabs):
    channel, _, served = tabs
    await one.do("connect")
    given = to(one, one.cfg.locale.cancel_words[0])
    for _ in range(2):
        assert await channel.dispatch(given) is True
    assert one.last() == one.say("stopped")
    assert served == []


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("thread", [None, "5"])
async def test_a_brave_key_in_the_owners_chat_is_deleted_and_not_used(one, tabs, asked, thread):
    channel, gatekeeper, _ = tabs
    if asked:
        await one.do("connect")
    given = to(one, KEY, thread=thread)
    assert await channel.dispatch(given) is True
    assert channel.secret_taken(given)
    await one.setup.settle()
    assert one.tried == []
    assert one.deleted == [(OWNER, 10)]
    rows = one.conn.execute("SELECT payload FROM outbound WHERE bot != 'service'").fetchall()
    assert [json.loads(row["payload"])["text"] for row in rows] == [one.say("key_own_chat")]
    assert gatekeeper.journal.get(9010) is None


@pytest.mark.parametrize("text", [OTHER, f"what is {KEY}", "hello"])
async def test_no_other_text_of_the_owners_chat_is_touched(one, tabs, text):
    channel, gatekeeper, _ = tabs
    await one.do("connect")
    assert await channel.dispatch(to(one, text, thread=None)) is False
    assert gatekeeper.journal.get(9010) is not None
    assert one.deleted == []


async def test_without_tabs_the_one_chat_takes_the_key_it_waits_for(one, tabs):
    """Only one of Brave's own form: everything else the owner writes stands in this chat too."""
    channel, gatekeeper, _ = tabs
    one.tab, one.one_chat = None, True
    await one.do("connect")
    for number, text in enumerate([OTHER, f"see {OTHER}", "GB33BUKB20201555555555"], 20):
        assert await channel.dispatch(to(one, text, thread=None, message_id=number)) is False
    assert await channel.dispatch(to(one, f"see {OTHER} and {NEW}", thread=None, message_id=30)) is True
    await one.setup.settle()
    assert one.last() == one.say("key_among")
    for _ in range(2):  # OpenClaw brings it again
        assert await channel.dispatch(to(one, KEY, thread=None, message_id=31)) is True
        await one.setup.settle()
    assert one.key() == KEY
    assert one.tried == [KEY]
    assert await channel.dispatch(to(one, NEW, thread=None, message_id=32)) is True
    await one.setup.settle()
    assert one.last() == one.say("key_unasked")
    assert [gatekeeper.journal.get(9000 + number) for number in (30, 31, 32)] == [None] * 3
    assert one.deleted == [(OWNER, 30), (OWNER, 31), (OWNER, 32)]


async def test_tabs_that_did_not_start_make_no_service_chat_of_the_owners_own(one, tabs):
    channel, _, _ = tabs
    one.tab = None
    await one.do("connect")
    assert await channel.dispatch(to(one, one.cfg.locale.cancel_words[0], thread=None)) is False
    assert await channel.dispatch(to(one, f"see {KEY}", thread=None, message_id=11)) is False
    assert await channel.dispatch(to(one, KEY, thread=None, message_id=12)) is True
    await one.setup.settle()
    assert one.tried == []


async def test_a_members_chat_is_not_touched(one, tabs):
    channel, _, _ = tabs
    assert await channel.dispatch(facts(KEY)) is False


async def test_a_failure_says_nothing_of_the_key(one, tabs, caplog, monkeypatch):
    channel, gatekeeper, _ = tabs
    await one.do("connect")

    def broken(*_, **__):
        raise RuntimeError(KEY)

    monkeypatch.setattr(one.setup, "_take", broken)
    given = to(one, KEY)
    assert await channel.dispatch(given) is True
    await one.setup.settle()
    assert channel.secret_taken(given)
    assert gatekeeper.journal.get(9010) is None
    assert KEY not in caplog.text
    assert one.deleted == [(OWNER, 10)]
    assert one.last() == one.say("key_failed", word=one.cfg.locale.cancel_words[0])


async def test_what_the_plugin_holds_back_while_core_is_down(one):
    assert one.setup.waiting() == []
    await one.do("connect")
    [wait] = one.setup.waiting()
    now = int(one.now)
    assert wait["chat"] == OWNER
    assert (wait["asked"], wait["until"], wait["late"]) == (now, now + 3 * 3600, now + 27 * 3600)
    assert (wait["form"], wait["thread"]) == ("key", 77)
    one.now += 28 * 3600
    assert one.setup.waiting() == []


# ---- on and off ------------------------------------------------------------------------------------------------------
async def test_on_waits_for_the_restart_and_off_does_not(one):
    store(one, people=["member"])
    text, buttons = await one.do("on:owner")
    assert text.startswith(one.say("on_soon", person="Owner"))
    assert one.cfg.locale.service_text("module_own_soon", person="Owner") in text
    assert "Member: on" in text
    assert list(buttons.values()) == ["off:owner", "off:member", "connect"]
    assert set(one.people()) == {"owner", "member"}
    assert one.searchers == {"member"}
    text, _ = await one.do("off:member")
    assert text.startswith(one.say("off", person="Member"))
    assert one.searchers == set()
    assert one.people() == ("owner",)


async def test_who_had_it_at_the_start_gets_it_back_at_once(one):
    store(one, people=["member"])
    await one.do("off:member")
    text, _ = await one.do("on:member")
    assert text.startswith(one.say("on", person="Member"))
    assert one.searchers == {"member"}
    assert one.marks() == set()


async def test_over_the_budget_nothing_changes(one, monkeypatch):
    store(one)
    monkeypatch.setattr("klepa_core.modules.desk.TOKEN_BUDGET", 100)
    text, buttons = await one.do("on:member")
    assert "tokens" in text
    assert one.people() == ()
    assert "on:member" in buttons.values()


async def test_the_desk_counts_who_will_have_it(one):
    store(one)
    assert "member" not in one.desk.searchers
    await one.do("on:member")
    assert "member" in one.desk.searchers


async def test_a_config_that_cannot_be_written_changes_nothing(one, monkeypatch):
    store(one, people=["member"])

    def broken(*_):
        raise OSError("read-only")

    monkeypatch.setattr("klepa_core.searchsetup.set_web_search", broken)
    text, buttons = await one.do("off:member")
    assert text.startswith(one.say("unchanged"))
    assert one.searchers == {"member"}
    assert "off:member" in buttons.values()


async def test_presses_that_mean_nothing_any_more(one):
    assert (await one.do("on:member"))[0] == one.say("card", month=1000)  # the key is gone
    assert (await one.do("on:nobody"))[0] == one.cfg.locale.service_text("module_unknown")
    assert (await one.do("sideways"))[0] == one.cfg.locale.service_text("module_unknown")
    assert one.people() == ()


# ---- the restart -----------------------------------------------------------------------------------------------------
async def test_core_restarts_when_nobody_talks(one):
    store(one)
    await one.do("on:member")
    assert one.marks() == {TELL}
    one.mono += 20
    await one.do("on:owner")
    one.mono += 20
    one.setup.tick()
    assert not one.stop.is_set()  # half a minute after the last press
    one.mono += 11
    one.quiet = False
    one.setup.tick()
    assert not one.stop.is_set()
    one.quiet, one.upgrading = True, True
    one.setup.tick()
    assert not one.stop.is_set()  # the upgrade does it
    one.upgrading = False
    one.setup.tick()
    assert one.stop.is_set()
    assert one.setup.restart


async def test_a_message_nobody_answers_holds_the_restart_for_ten_minutes_and_a_turn_for_longer(one):
    """A file may wait a day for a reader that is not there."""
    store(one)
    await one.do("on:member")
    one.waits = True
    one.mono += 600
    one.setup.tick()
    assert not one.stop.is_set()
    one.mono += 31
    one.quiet = False
    one.setup.tick()
    assert not one.stop.is_set()
    one.quiet = True
    one.setup.tick()
    assert one.stop.is_set()


async def test_with_the_gateway_down_nobody_can_be_interrupted(one):
    store(one)
    await one.do("on:member")
    one.quiet = one.running = False
    one.mono += 31
    one.setup.tick()
    assert one.stop.is_set()


async def test_on_and_off_again_is_no_restart(one):
    store(one, people=["owner"])
    await one.do("on:member")
    await one.do("off:member")
    assert one.marks() == set()
    one.mono += 100
    one.setup.tick()
    assert not one.stop.is_set()


async def test_a_key_that_is_tried_holds_the_restart(one):
    store(one)
    await one.do("on:member")
    await one.do("connect")
    one.gate = asyncio.Event()
    await one.bot.handle({"message": one.message(NEW)})
    one.mono += 31
    one.setup.tick()
    assert not one.stop.is_set()
    one.gate.set()
    await one.setup.settle()
    one.mono += 31
    one.setup.tick()
    assert one.stop.is_set()


async def test_a_new_key_needs_a_restart_while_somebody_has_search(one):
    store(one, people=["member"])
    await one.do("connect")
    said = await one.send(NEW)
    assert said[1].startswith(one.say("key_new_works"))
    assert one.marks() == {TELL}
    one.mono += 31
    one.setup.tick()
    assert one.stop.is_set()


async def test_a_first_key_is_not_called_a_new_one(one):
    """The command named somebody before there was a key."""
    set_web_search(one.cfg.source, ["member"])
    one.start()
    await one.do("connect")
    said = await one.send(KEY)
    assert said[1].startswith(one.say("key_works"))
    assert one.cfg.locale.service_text("module_own_soon", person="Member") in said[1]
    assert one.marks() == {TELL}


async def test_a_config_broken_by_hand_takes_nobody_off_the_card(one):
    store(one, people=["member"])
    one.cfg.source.write_text("not [ a config")
    assert "Member: on" in (await one.do("card"))[0]
    assert "member" in one.desk.searchers


async def test_the_same_key_again_needs_none(one):
    store(one, people=["member"])
    await one.do("connect")
    said = await one.send(KEY)
    assert said[1].startswith(one.say("key_works"))
    assert one.marks() == set()


async def test_after_the_start_she_says_once_who_has_it(one):
    store(one, people=["member"])
    await one.do("on:owner")
    one.start()
    one.running = False
    count = len(one.sent())
    one.setup.tick()
    assert len(one.sent()) == count
    one.running = True
    one.setup.tick()
    assert one.last() == one.say("on_now", people="Owner, Member")
    assert one.marks() == set()
    count = len(one.sent())
    one.setup.tick()
    one.mono += 1000
    one.setup.tick()
    assert len(one.sent()) == count
    assert not one.stop.is_set()


async def test_with_nobody_left_she_says_nothing(one):
    store(one)
    await one.do("on:owner")
    set_web_search(one.cfg.source, [])
    one.start()
    count = len(one.sent())
    one.setup.tick()
    assert len(one.sent()) == count
    assert one.marks() == set()


async def test_a_config_edited_by_hand_restarts_nothing(one):
    store(one)
    set_web_search(one.cfg.source, ["member"])
    one.mono += 1000
    one.setup.tick()
    assert not one.stop.is_set()
    assert one.marks() == set()


async def test_the_loop_ends_with_core_and_lets_a_deletion_finish(one):
    running = asyncio.create_task(one.setup.run(one.stop))
    await one.do("connect")
    await one.bot.handle({"message": one.message(KEY)})
    one.stop.set()
    await asyncio.wait_for(running, 5)
    assert one.deleted == [(OWNER, 50)]


# ---- Brave ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("status", "outcome"),
    [(200, "ok"), (422, "unknown"), (401, "refused"), (402, "refused"), (403, "refused"), (400, "failed"),
     (429, "failed"), (503, "failed"), (302, "failed")],
)  # fmt: skip
async def test_what_braves_answer_means(monkeypatch, caplog, status, outcome):
    asked = []

    async def answer(request):
        asked.append((request.headers["X-Subscription-Token"], dict(request.query)))
        return web.Response(status=status, headers={"Location": "/elsewhere"} if status == 302 else {}, text=KEY)

    app = web.Application()
    app.router.add_get("/{path:.*}", answer)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(searchsetup, "TRY_URL", str(server.make_url("/search?q=weather&count=1")))
        assert await searchsetup.try_key(session, KEY) == outcome
    assert asked == [(KEY, {"q": "weather", "count": "1"})]
    assert KEY not in caplog.text


async def test_no_answer_at_all_is_no_verdict(monkeypatch, caplog):
    [port] = free_ports(1)
    monkeypatch.setattr(searchsetup, "TRY_URL", f"http://127.0.0.1:{port}/")
    async with aiohttp.ClientSession() as session:
        assert await searchsetup.try_key(session, KEY) == "failed"
    assert KEY not in caplog.text


# ---- in Core ---------------------------------------------------------------------------------------------------------
def test_who_is_talking(core_db):
    from klepa_core.app import _nobody_talks

    _, conn, _ = core_db
    quiet = lambda waiting=True: _nobody_talks(conn, [OWNER, MEMBER], lambda: "boot", waiting)  # noqa: E731
    assert quiet()
    now = time.time()
    conn.execute(
        "INSERT INTO host_message(id, kind, chat_id, sender_id, message_id, source_update_id, created_at, date) "
        "VALUES (1, 'text', ?, ?, 5, 5, ?, 0)",
        (MEMBER, MEMBER, now),
    )
    assert not quiet()
    assert quiet(waiting=False)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, expires_at) VALUES ('run-1', 'boot', ?, ?, ?)",
        (MEMBER, MEMBER, now + 100),
    )
    assert not quiet(waiting=False)
    conn.execute("DELETE FROM host_run")
    conn.execute("UPDATE host_message SET created_at = ?", (now - 2 * 86_400,))
    assert quiet()
    conn.execute("UPDATE host_message SET created_at = ?, answered_at = ?", (now, now))
    assert quiet()


async def test_the_whole_way_with_a_service_bot_of_its_own(
    fake_tg, service_tg, channel_config, install, monkeypatch, caplog
):
    monkeypatch.setattr(searchsetup, "CALM_SECONDS", 0.0)

    async def works(session, key):
        return "ok"

    monkeypatch.setattr(searchsetup, "try_key", works)
    cfg = channel_service_cfg(channel_config, install, service_tg)

    async def pressed(label):
        """The newest button with these words."""

        def found():
            for item in reversed(service_tg.sent):
                for row in (item["params"].get("reply_markup") or {}).get("inline_keyboard", []):
                    for button in row:
                        if button["text"] == label:
                            return item["message"], button["callback_data"]
            return None

        await until(found, core.core)
        service_tg.press(OWNER, *found())

    async with ChannelCore(cfg, monkeypatch, fake_tg) as core:
        service_tg.add_text(OWNER, "/status")
        for label in ("Modules", "About: Web search", "Connect"):
            await pressed(label)
        await until(lambda: any("I wait for three hours" in text for text in sent_texts(service_tg)), core.core)
        service_tg.add_text(OWNER, KEY)
        await pressed("Turn on: Member")
        assert await asyncio.wait_for(core.core, 30) is True
    assert cfg.brave_key_path.read_text() == KEY
    assert load_config(cfg.source).searchers == ("member",)
    assert KEY not in caplog.text
    marks = query(cfg, "SELECT class FROM alert_state WHERE class LIKE 'web_search%'")
    assert [row["class"] for row in marks] == [TELL]
    for path in cfg.data_dir.rglob("*"):
        if path.is_file() and path != cfg.brave_key_path:
            assert KEY.encode() not in path.read_bytes(), path.name
