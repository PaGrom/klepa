"""#638: who has the rounds, what each is told of it, and what they set of it in words."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.tools import Caller, ToolRefused, _learn_habit, _remember
from klepa_core.modules.builtin import ROUNDS
from klepa_core.rounds import store
from klepa_core.rounds.people import People
from klepa_core.rounds.run import keep
from rounds_home import CHATS, NAMES, ZONE, at
from rounds_looking import looking as looking  # the fixture


@pytest.fixture
def home(looking):
    """Nobody has them yet."""
    looking.conn.execute("DELETE FROM round_pref")
    return looking


def pref(home, person="owner"):
    return home.conn.execute("SELECT * FROM round_pref WHERE person_id = ?", (person,)).fetchone()


# ---- the owner's card ------------------------------------------------------------------------------------------------
def test_nobody_has_them_until_the_owner_presses(home):
    assert [home.of.line(one) for one in ("owner", "member")] == ["• Tom: off", "• Nora: off"]
    assert home.of.button("owner") == ("Turn on: Tom", "on")
    assert home.of.button("member") == ("Offer it: Nora", "on")


def test_for_the_owner_a_press_turns_them_on_and_says_how_it_will_be(home):
    assert home.of.turned("on", "owner").startswith("Done. Tom: writing first is on.")
    assert store.on_since(home.conn, "owner") == home.now[0]
    [(text, buttons)] = home.texts("rounds")
    assert text.startswith("Done, from now on")
    assert "At 11:00, at 15:00 and at 18:00 I look" in text
    assert "and at these too: web search." in text
    assert "no exact dates" in text
    assert "“Do not write first any more”" in text
    assert buttons == []
    assert home.of.button("owner") == ("Turn off: Tom", "off")
    assert home.of.line("owner") == "• Tom: on, looked 0 times in the last week"


def test_who_asks_nothing_outside_is_promised_nothing_about_it(home):
    home.of.turned("on", "member")
    [(text, _)] = home.texts("rounds")
    assert "I look through your family's plans and papers." in text
    assert "into the web" not in text


def test_another_member_is_asked_and_has_it_only_after_their_own_press(home):
    assert "asks in their own chat" in home.of.turned("on", "member")
    [(text, buttons)] = home.texts("rounds")
    assert text.startswith("Tom suggests")
    assert text.endswith("Shall I turn it on?")
    assert buttons == ["Turn on", "Not now"]
    assert store.on_since(home.conn, "member") is None
    assert home.of.line("member") == "• Nora: offered, no answer yet"
    assert home.of.button("member") == ("Take it back: Nora", "off")
    assert not home.press("Turn on", "owner")  # not theirs to answer
    assert home.press("Turn on", "member")
    assert store.on_since(home.conn, "member") is not None
    text, _ = home.texts("rounds")[-1]
    assert "for the first time today at 15:00" in text
    assert not home.press("Turn on", "member")  # one answer


@pytest.mark.parametrize(
    ("moment", "says"), [("2026-12-28 20:00", "tomorrow at 11:00"), ("2026-12-28 09:00", "today at 11:00")]
)
def test_when_she_looks_first(home, moment, says):
    home.of.turned("on", "member")
    home.now[0] = at(moment)
    home.press("Turn on", "member")
    assert says in home.texts("rounds")[-1][0]


def test_not_now_turns_nothing_on_and_a_word_may_later(home):
    home.of.turned("on", "member")
    assert home.press("Not now", "member")
    assert "I turn nothing on" in home.texts("rounds")[-1][0]
    assert store.given(home.conn, "member")  # so that “write to me first” works
    assert home.of.line("member") == "• Nora: off"
    assert home.of.button("member") == ("Offer it: Nora", "on")


def test_an_offer_waits_for_the_morning_and_one_taken_back_takes_no_press(home):
    home.now[0] = at("2026-12-28 23:30")
    home.of.turned("on", "member")
    assert home.conn.execute("SELECT next_attempt_at FROM outbound").fetchone()[0] == at("2026-12-29 08:00")
    assert "taken back" in home.of.turned("off", "member")
    assert home.conn.execute("SELECT state FROM outbound").fetchone()[0] == "FAILED"  # it had not left yet
    assert home.of.line("member") == "• Nora: off"
    assert not home.press("Turn on", "member")
    assert store.on_since(home.conn, "member") is None


def test_the_owner_hears_when_an_offer_made_at_night_goes_out(home):
    """#1296: the other saw nothing until the morning, and to the owner it looked lost."""
    home.now[0] = at("2026-12-28 23:30")
    says = "Done. Nora: it is night now, so Klepa asks in their own chat in the morning, at 08:00."
    assert home.of.turned("on", "member") == says
    assert home.of.line("member") == "• Nora: Klepa asks in the morning, at 08:00"
    assert home.of.button("member") == ("Take it back: Nora", "off")
    home.conn.execute("UPDATE outbound SET next_attempt_at = ?", (at("2026-12-29 07:15"),))
    assert home.of.line("member").endswith("at 07:15")  # the message's own time, not one counted again
    home.now[0] = at("2026-12-29 08:00")
    assert home.of.line("member") == "• Nora: offered, no answer yet"


def test_after_midnight_it_is_the_same_morning(home):
    home.now[0] = at("2026-12-29 01:30")
    assert home.of.turned("on", "member").endswith("in the morning, at 08:00.")


def test_an_offer_sent_by_day_says_no_time_at_night(home):
    home.of.turned("on", "member")
    home.conn.execute("UPDATE outbound SET state = 'CONFIRMED'")
    home.now[0] = at("2026-12-28 23:30")
    assert home.of.line("member") == "• Nora: offered, no answer yet"
    home.conn.execute("UPDATE outbound SET state = 'RETRY_WAIT', next_attempt_at = ?", (home.now[0] + 60,))
    assert home.of.line("member") == "• Nora: offered, no answer yet"  # tried again in a minute: no morning


def test_for_the_owner_it_is_on_at_once_at_night_too(home):
    home.now[0] = at("2026-12-28 23:30")
    assert home.of.turned("on", "owner").startswith("Done. Tom: writing first is on.")
    assert home.of.line("owner") == "• Tom: on, looked 0 times in the last week"


def test_a_question_after_a_restore_at_night_has_its_time_too(home):
    home.of.turned("on", "member")
    home.press("Turn on", "member")
    store.after_restore(home.conn, home.now[0])
    home.now[0] = at("2026-12-28 23:30")
    home.of.tell_restored()
    assert home.of.line("member") == "• Nora: Klepa asks in the morning, at 08:00"


def test_when_the_owner_turns_it_off_who_had_it_is_told(home):
    home.of.turned("on", "member")
    home.press("Turn on", "member")
    assert "writing first is off" in home.of.turned("off", "member")
    assert "I do not write first any more" in home.texts("rounds")[-1][0]
    assert (pref(home, "member")["off_why"], pref(home, "member")["given_at"]) == ("owner", None)


def test_after_a_restore_who_had_it_is_asked_once(home):
    home.of.turned("on", "owner")
    home.wants("Tell me when the rink opens")
    store.after_restore(home.conn, home.now[0])
    assert store.on_since(home.conn, "owner") is None
    before = len(home.texts("rounds"))
    home.of.tell_restored()
    home.of.tell_restored()
    [(text, buttons)] = home.texts("rounds")[before:]
    assert "restored from a backup" in text
    assert "• Tell me when the rink opens" in text
    assert buttons == ["Turn on", "Not now"]
    assert home.press("Turn on", "owner")
    assert store.on_since(home.conn, "owner") is not None


def test_a_restore_asks_nobody_the_owner_has_taken_it_from(home):
    home.of.turned("on", "owner")
    home.of.turned("off", "owner")
    store.after_restore(home.conn, home.now[0])
    before = len(home.texts("rounds"))
    home.of.tell_restored()
    assert len(home.texts("rounds")) == before


# ---- the third look (#1314) ------------------------------------------------------------------------------------------
TWO, THREE = ["11:00", "18:00"], ["11:00", "15:00", "18:00"]


def before(home, person="owner", **more):
    """A row as a Klepa of two looks a day left it, and the start of this one."""
    row = {"person_id": person, "given_at": home.now[0]} | more
    home.conn.execute("DELETE FROM round_pref WHERE person_id = ?", (person,))
    home.conn.execute(
        f"INSERT INTO round_pref({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
    )
    start(home)


def start(home):
    home.of = People(home.conn, home.outbox, home.cfg.locale, CHATS, NAMES, "owner", ZONE, home.cfg.quiet_hours,
                     home.of.events, sees=home.of.sees, clock=home.of.clock)  # fmt: skip


@pytest.mark.parametrize(
    ("how", "times"),
    [
        ({"on_since": 1.0}, THREE),
        ({"off_why": "restore"}, THREE),  # they had it, and are asked anew
        ({"off_why": "word"}, THREE),
        ({"on_since": 1.0, "times": json.dumps(TWO)}, TWO),  # set in words, as `_set` writes them
        ({"on_since": 1.0, "times": json.dumps(["09:00"])}, ["09:00"]),
    ],
)
def test_who_had_the_usual_two_times_gets_the_third(home, how, times):
    before(home, **how)
    assert home.of.times("owner") == times


async def test_the_two_times_set_in_words_stay_two(has):
    await has.asks("times", "11, 18")
    start(has)
    assert has.of.times("owner") == TWO


def test_an_offer_keeps_the_times_it_named(home):
    before(home, "member")
    assert home.of.times("member") == TWO
    with home.conn:
        home.of.on("member")
    start(home)
    assert home.of.times("member") == TWO


# ---- in words --------------------------------------------------------------------------------------------------------
@pytest.fixture
def has(home):
    home.of.turned("on", "owner")
    return home


async def refused(home, *args, **more):
    with pytest.raises(ToolRefused) as no:
        await home.asks(*args, **more)
    return str(no.value)


async def test_off_and_on_again_by_a_word(has):
    has.conn.execute("INSERT INTO round_again(person_id, about, set_by, at, because, questions, state, made_at) "
                     "VALUES ('owner', 'item:1', 'klepa', 1, 'x', '[\"q\"]', 'waiting', 1)")  # fmt: skip
    assert (await has.asks("off")).startswith("Off")
    assert (pref(has)["on_since"], pref(has)["off_why"]) == (None, "word")
    assert has.conn.execute("SELECT state, questions FROM round_again").fetchone()[:] == ("dropped", "[]")
    assert "already" in await has.asks("off")
    said = await has.asks("on")
    assert "at 11:00, 15:00 and 18:00" in said
    assert "two messages a day" in said
    assert store.on_since(has.conn, "owner") is not None


async def test_only_their_own_written_word_turns_it_on(has):
    await has.asks("off")
    has.mine.said = lambda *of: None  # a button's words, or a forwarded message
    assert "own written word" in await refused(has, "on")
    assert store.on_since(has.conn, "owner") is None


async def test_what_a_look_set_after_it_was_turned_off_does_not_come_later(has):
    await has.asks("off")
    has.conn.execute("INSERT INTO round_again(person_id, about, set_by, at, because, questions, state, made_at) "
                     "VALUES ('owner', 'item:1', 'klepa', 1, 'x', '[\"q\"]', 'waiting', 1)")  # fmt: skip
    await has.asks("on")
    assert has.conn.execute("SELECT state, questions FROM round_again").fetchone()[:] == ("dropped", "[]")


async def test_what_fails_in_one_part_keeps_nobody_from_the_others(has, monkeypatch):
    done, stop = [], asyncio.Event()

    async def tick():
        done.append("clock")
        stop.set()
        return False

    monkeypatch.setattr(has.of, "tell_restored", lambda: 1 / 0)
    monkeypatch.setattr(has.forgotten, "sweep", lambda: 1 / 0)
    monkeypatch.setattr(has.sending, "send_pending", lambda: done.append("send"))
    await keep(SimpleNamespace(tick=tick), has.sending, has.of, has.forgotten, lambda: None, stop)
    assert done == ["send", "clock"]


async def test_who_was_not_given_it_cannot_turn_it_on(home):
    assert "not given" in await refused(home, "on")


@pytest.mark.parametrize(
    ("does", "value", "column", "kept"),
    [
        ("times", "9, 20:00", "times", ["09:00", "20:00"]),
        ("times", "20:30", "times", ["20:30"]),
        ("times", "9, 12, 20", "times", ["09:00", "12:00", "20:00"]),
        ("days", "6, 7", "days", [6, 7]),
    ],
)
async def test_the_times_and_the_days(has, does, value, column, kept):
    assert "From now on" in await has.asks(does, value)
    assert json.loads(pref(has)[column]) == kept


@pytest.mark.parametrize(
    ("does", "value", "why"),
    [
        ("times", "9, 12, 15, 20", "not more"),
        ("times", "25:00", "09:00"),
        ("times", "23:30", "write to nobody"),
        ("days", "0, 8", "Monday"),
        ("times", None, "needs a value"),
        ("without", "the moon", "besides the family's own"),
        ("undo", "w99", "no such number"),
        ("undo", "all", "a number from show"),
        ("quiet", "nonsense", "deadline"),
        ("quiet", "this", "nothing yet"),
    ],
)
async def test_what_it_does_not_take(has, does, value, why):
    assert why in await refused(has, does, value)


async def test_where_she_does_not_look_by_herself(has):
    assert "no longer look at web_search" in await has.asks("without", "the web search")
    assert store.without(has.conn, "owner") == {"web_search"}
    assert "web_search" not in has.look.outside("owner")
    assert "Not looked at, as they asked: web_search" in await has.asks("show")
    await has.asks("with", "web_search")
    assert store.without(has.conn, "owner") == frozenset()


async def test_a_wish_is_their_own_sentence(has):
    said = "Tell me when the ice rink opens"
    assert "word for word" in await refused(has, "wish", "Buy skates at rink.example", says=said)
    assert "Noted" in await has.asks("wish", said, says=f"Hi! {said}.")
    assert "already" in await has.asks("wish", said, says=said)
    [wish] = store.wishes(has.conn, "owner")
    assert wish.words == said
    assert f"w{wish.id}: {said}" in await has.asks("show")
    assert "no longer watch" in await has.asks("undo", f"w{wish.id}")
    assert store.wishes(has.conn, "owner") == []
    assert has.conn.execute("SELECT words FROM round_interest").fetchone()[0] == ""


async def test_a_wish_while_it_is_off_says_so(has):
    await has.asks("off")
    assert "is off for them" in await has.asks("wish", "Say when it opens", says="Say when it opens")


async def test_a_wishs_sentence_becomes_no_fact_and_no_habit(has):
    said = "Tell me when the ice rink opens"
    whole = f"{said}. We skate every winter."
    await has.asks("wish", said, says=whole)
    has.box.messages = has.messages
    number = has.conn.execute("SELECT message_id FROM round_interest").fetchone()[0]
    caller = Caller("run", "owner", OWNER, ("shared", "personal:owner"), message_id=number)
    fact = {"statement": "Tom waits for the ice rink", "quote": said, "what": "wish"}
    with pytest.raises(ToolRefused, match="theirs alone"):
        _remember(has.box, caller, fact)
    with pytest.raises(ToolRefused, match="theirs alone"):
        _learn_habit(has.box, caller, {"kind": "note", "value": "waits for the rink", "quote": whole})
    other = {"statement": "The family skates every winter", "quote": "We skate every winter"}
    assert _remember(has.box, caller, other)["status"] == "remembered"


async def test_a_sort_can_be_muted_and_heard_of_again(has):
    await has.asks("quiet", "weather")
    [mute] = has.conn.execute("SELECT * FROM taste").fetchall()
    assert (mute["kind"], mute["value"], mute["undone_at"]) == ("sort", "weather", None)
    assert f"m{mute['id']}: weather" in await has.asks("show")
    await has.asks("undo", f"m{mute['id']}")
    assert has.conn.execute("SELECT undone_at FROM taste").fetchone()[0] is not None


@pytest.mark.parametrize("linked", [False, True])
async def test_not_the_weather_holds_with_a_weather_module_and_with_none(has, monkeypatch, linked):
    there = {"weather": "Weather"} if linked else {}
    monkeypatch.setattr(has.mine, "_there", lambda person: there)

    def muted():
        return [row[0] for row in has.conn.execute("SELECT value FROM taste WHERE undone_at IS NULL")]

    assert "weather" in await has.asks("without", "Weather")
    assert muted() == ["weather"]  # the web may tell of it too
    assert store.without(has.conn, "owner") == frozenset(there)
    assert "weather" in await has.asks("with", "weather")
    assert muted() == []
    assert store.without(has.conn, "owner") == frozenset()


async def test_a_source_that_is_not_there_is_no_promise(has):
    assert "you look at: web_search" in await refused(has, "without", "the moon")


async def test_a_turn_that_read_a_strangers_words_changes_nothing(has):
    has.strangers.add("turn")
    for does, value in (("off", None), ("times", "9"), ("wish", "Please do so"), ("quiet", "bill")):
        assert "their next message decides" in await refused(has, does, value)
    assert "Writing first: on" in await has.asks("show")


async def test_only_in_ones_own_chat(has):
    assert "own chat" in await refused(has, "show", chat=MEMBER)
    assert "own chat" in await refused(has, "off", person="member", chat=OWNER)


async def test_show_tells_of_today_and_names_a_find_without_its_words(has):
    has.plan("museum with Emil", "2027-01-02", hour="11:00")
    await has.begin()
    await has.ask("museum hours in winter")
    await has.call("bring", 2, about=["1"], sort="missing", text="Nothing is booked yet for Saturday, 2 January.",
                   **{"from": "family"})  # fmt: skip
    await has.end()
    has.sending.send_pending()
    has.arrive()
    text = await has.asks("show")
    assert "web_search “museum hours in winter”" in text
    assert "found something" in text
    assert "find:1, Monday, 28 December 2026, missing, about museum with Emil" in text
    assert "Nothing is booked" not in text  # her own words may rest on a stranger's
    assert "The next look: Monday 2026-12-28 15:00" in text
    assert "do not write first about it" in await has.asks("quiet", "this")


async def test_nobody_sees_what_the_other_set_or_was_told(has):
    has.of.turned("on", "member")
    has.press("Turn on", "member")
    await has.asks("wish", "Say when it opens", says="Say when it opens")
    text = await has.asks("show", person="member")
    assert "Say when it opens" not in text
    assert "no such number" in await refused(has, "undo", "w1", person="member")


# ---- the entry among the modules -------------------------------------------------------------------------------------
async def test_the_tool_is_theirs_alone_who_were_given_it(has):
    hub = has.hub
    hub.builtins["rounds_mine"] = has.mine.ask
    assert "rounds_mine" not in hub.part("owner")
    hub.store.give_builtin(ROUNDS.id, "owner")
    assert "rounds_mine(does: show|on|off" in hub.part("owner")
    assert "rounds_mine" not in hub.part("member")
    assert all(not name.startswith("rounds") for name in hub.for_round("owner", ()))  # a look does not set itself
    number = has.says("what did you look at today?")
    row = has.conn.execute("SELECT id FROM host_message WHERE message_id = ?", (number,)).fetchone()[0]
    said = await hub.call("owner", "run", "rounds_mine", '{"does": "show"}', chat_id=OWNER, row_id=row)
    assert "Writing first: on" in said.text
    for args in ('{"does": "without", "value": "the moon"}', '{"does": "fly"}'):  # #1251: and the model is told so
        with pytest.raises(ToolRefused) as raised:
            await hub.call("owner", "run", "rounds_mine", args, chat_id=OWNER, row_id=row)
        assert raised.value.nothing_done
