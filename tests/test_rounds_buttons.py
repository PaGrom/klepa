"""#638: the buttons under a find, what a press of theirs settles, and how a find is forgotten."""

import json

import pytest

from helpers import MEMBER, OWNER
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.host.reactions import Reactions
from klepa_core.host.recent import Recent
from klepa_core.host.tools import Caller, ToolRefused, _forget
from klepa_core.knowledge import Refused
from klepa_core.rounds import store
from klepa_core.rounds.mine import mute
from rounds_home import ZONE
from rounds_looking import looking as looking  # the fixture

TEXT = "Nothing is booked yet for the museum on Saturday, 2 January."


async def find(looking, *, about=("1",), sort="missing", text=TEXT, **more):
    """A find of theirs that has reached them."""
    await looking.begin()
    await looking.call("bring", 2, about=list(about), sort=sort, text=text, **more)
    await looking.end()
    assert looking.sending.send_pending() == 1
    looking.arrive()
    return looking.conn.execute("SELECT MAX(id) FROM find").fetchone()[0]


@pytest.fixture
async def told(looking):
    looking.item_id = looking.plan("museum with Emil", "2027-01-02", hour="11:00")
    looking.find_id = await find(looking, do="put it down")
    return looking


def tastes(looking):
    rows = looking.conn.execute("SELECT kind, value FROM taste WHERE undone_at IS NULL ORDER BY id")
    return [tuple(row) for row in rows]


def pressed(looking):
    return looking.conn.execute("SELECT pressed FROM find").fetchone()[0]


def last_edit(looking):
    sql = "SELECT payload FROM outbound WHERE method = 'editMessageText' ORDER BY id DESC LIMIT 1"
    row = looking.conn.execute(sql).fetchone()
    payload = json.loads(row[0])
    lines = (payload.get("reply_markup") or {}).get("inline_keyboard", [])
    return payload["text"], [button["text"] for line in lines for button in line]


# ---- under the find --------------------------------------------------------------------------------------------------
def test_a_find_has_what_to_do_with_it_and_whether_it_was_of_use(told):
    assert told.texts("find") == [(TEXT, ["Put this down", "Useful", "Not for me"])]
    actions = [row[0] for row in told.conn.execute("SELECT action FROM button_action ORDER BY rowid")]
    assert actions == ["answer:Put this down", "find:1:useful", "find:1:not"]


def test_useful_is_kept_and_nothing_is_asked(told):
    assert not told.press("Useful", "member")
    assert told.press("Useful")
    assert pressed(told) == "useful"
    assert not told.press("Not for me")  # answered
    assert told.texts("find_no") == []
    assert tastes(told) == []
    markup = json.loads(told.conn.execute("SELECT payload FROM outbound ORDER BY id DESC LIMIT 1").fetchone()[0])
    labels = [button["text"] for line in markup["reply_markup"]["inline_keyboard"] for button in line]
    assert labels == ["Put this down", "✓ Useful", "Not for me"]
    used = told.conn.execute("SELECT used_at FROM button_action WHERE action LIKE 'answer:%'").fetchone()[0]
    assert used is None  # it can still be put down


# ---- not for them ----------------------------------------------------------------------------------------------------
async def test_not_for_me_asks_about_what_and_only_this_mutes_the_matter(told):
    assert told.press("Not for me")
    assert pressed(told) == "not for me"
    [(text, buttons)] = told.texts("find_no")
    assert text == "Got it. What should I not write first about any more?"
    assert buttons == ["Only this", "Nothing about what is missing"]
    assert tastes(told) == []
    assert told.press("Only this")
    assert tastes(told) == [("matter", f"item:{told.item_id}")]
    assert last_edit(told) == ("All right, I will not come back to this.", ["Undo"])
    await told.begin()
    assert "not to hear of this" in await told.refused("bring", 2, about=["1"], sort="missing", text=TEXT)


def test_it_can_be_undone_for_a_day(told):
    told.press("Not for me")
    told.press("Nothing about what is missing")
    assert tastes(told) == [("sort", "missing")]
    assert last_edit(told)[0] == "All right, I will not write first about what is missing any more."
    row = told.conn.execute("SELECT expires_at FROM button_action WHERE action LIKE '%:undo'").fetchone()
    assert row[0] == told.now[0] + 86400
    assert told.press("Undo")
    assert tastes(told) == []
    assert pressed(told) is None
    assert last_edit(told) == ("Undone, all is as it was.", [])


async def test_a_sort_too_long_for_a_button_is_named_in_the_answer(told, monkeypatch):
    monkeypatch.setattr("klepa_core.rounds.buttons.LABEL_CHARS", 10)
    told.press("Not for me")
    assert told.texts("find_no")[0][1] == ["Only this", "Nothing of the kind"]
    told.press("Nothing of the kind")
    assert "about what is missing" in last_edit(told)[0]


async def test_nothing_from_a_letters_sender(looking):
    looking.conn.execute("INSERT INTO round(id, person_id, slot, state, queued_at, ended_at) VALUES "
                         "(77, 'owner', 'x', 'done', 1, 1)")  # fmt: skip
    looking.conn.execute("INSERT INTO round_matter(round_id, key, number, came, at) VALUES "
                         "(77, 'module:post:1:5', '1:5', 'told', 1)")  # fmt: skip
    looking.conn.execute("INSERT INTO module_seen(person_id, module_id, number, sender, seen_by, round_id, at) VALUES "
                         "('owner', 'post', '1:5', 'office@school.example', 'round', 77, 1)")  # fmt: skip
    looking.conn.execute("INSERT INTO find(round_id, person_id, about, sort, text, source, state, made_at) VALUES "
                         "(77, 'owner', 'module:post:1:5', 'awaited', 'The office wrote.', "
                         "'{\"sites\": [\"a.example\"], \"modules\": [\"post\"]}', 'waiting', ?)",
                         (looking.now[0],))  # fmt: skip
    looking.sending.hub = None
    looking.sending.still.hub = None
    assert looking.sending.send_pending() == 1
    looking.press("Not for me")
    assert looking.texts("find_no")[0][1] == [
        "Only this", "Nothing from this sender", "Nothing about answers you wait for"]  # fmt: skip
    looking.press("Nothing from this sender")
    assert tastes(looking) == [("sender", "office@school.example")]
    assert "from office@school.example" in last_edit(looking)[0]


async def test_a_wish_that_was_met_can_be_let_go_and_taken_up_again(looking):
    looking.wants()
    await find(looking, about=["w1"], sort="asked for", interest="w1", text="The green tiles are back.")
    assert looking.forgotten.find("owner", "find:1")  # the wish stands, and nothing of it is muted
    assert tastes(looking) == []
    assert len(store.wishes(looking.conn, "owner")) == 1
    looking.press("Not for me")
    assert looking.texts("find_no")[0][1] == ["Stop watching for this"]
    looking.press("Stop watching for this")
    assert store.wishes(looking.conn, "owner") == []
    looking.press("Undo")
    assert len(store.wishes(looking.conn, "owner")) == 1
    looking.conn.execute("UPDATE round_interest SET ended_at = ?", (looking.now[0],))
    looking.now[0] += 86400 + 60
    looking.forgotten.sweep()
    assert looking.conn.execute("SELECT words FROM round_interest").fetchone()[0] == ""


# ---- forgotten -------------------------------------------------------------------------------------------------------
def out_of_use(looking):
    """And nothing of it is erased: neither Core's row nor what was sent."""
    text, out, why = looking.conn.execute(
        "SELECT f.text, json_extract(o.payload, '$.text'), f.why FROM find f JOIN outbound o ON o.idempotency_key = "
        "'find:' || f.id").fetchone()  # fmt: skip
    assert text
    assert out.startswith(text)
    return why == "forgotten"


async def test_a_find_can_be_forgotten_by_itself(told):
    told.press("Useful")
    told.now[0] += 3600
    picture = await told.begin()
    assert "useful" in picture
    assert "told by you" in picture
    await told.end()
    told.forgotten.find("owner", "find:1")
    assert out_of_use(told)
    assert tastes(told) == [("matter", f"item:{told.item_id}")]  # she does not come back to it
    shown = await told.asks("show")
    assert "find:1" not in shown
    assert "an earlier matter" not in shown
    told.now[0] += 3600
    picture = await told.begin()
    assert "useful" not in picture  # no later look is told of it
    assert "not for them: anything about" in picture
    assert "told by you" not in picture
    assert "leave it" in str(await told.refused("bring", 2, about=["1"], sort="missing", text=TEXT))


def test_what_was_forgotten_by_itself_can_come_back(told):
    recent = Recent(told.conn, ZONE, clock=told.clock)
    told.forgotten.find("owner", "find:1")
    with pytest.raises(Refused, match="no such find"):
        told.forgotten.back("member", "find:1")
    told.forgotten.back("owner", "find:1")
    assert not out_of_use(told)
    assert tastes(told) == []
    assert "find:1" in recent.block(OWNER)
    with pytest.raises(Refused, match="not forgotten"):
        told.forgotten.back("owner", "find:1")
    told.forgotten.find("owner", "find:1")
    told.conn.execute("PRAGMA foreign_keys = OFF")
    told.conn.execute("DELETE FROM item")
    with pytest.raises(Refused, match="is gone"):
        told.forgotten.back("owner", "find:1")
    assert out_of_use(told)


def test_what_they_said_under_a_find_stays_when_it_comes_back(told):
    told.press("Not for me")
    told.press("Only this")
    told.forgotten.find("owner", "find:1")
    told.forgotten.back("owner", "find:1")
    assert tastes(told) == [("matter", f"item:{told.item_id}")]


async def test_the_tool_that_forgets_takes_it_from_who_it_was_written_to(told):
    def caller(person, chat):
        return Caller("run", person, chat, ("shared", f"personal:{person}"))

    told.box.messages = told.messages
    with pytest.raises(ToolRefused, match="no such find"):
        _forget(told.box, caller("member", MEMBER), {"item": "find:1"})
    done = _forget(told.box, caller("owner", OWNER), {"item": "find:1"})
    assert done["status"] == "hidden"
    assert "nothing is deleted" in done["say"]
    assert out_of_use(told)
    assert _forget(told.box, caller("owner", OWNER), {"item": "find:1", "undo": True})["status"] == "restored"
    assert not out_of_use(told)


async def test_a_find_goes_with_the_fact_it_told_of(looking):
    looking.plan("trip to the lake", "2027-01-02")
    fact = looking.fact("The lake house needs its own towels", "take our own towels to the lake house", days_ago=3)
    await looking.begin()
    looking.conn.execute("INSERT INTO round_question(round_id, tool, about, words, state, at) VALUES (?, 'web_search', "
                         "?, 'lake towels', 'asked', ?)", (looking.round, f"fact:{fact}", looking.now[0]))  # fmt: skip
    await looking.call("bring", 2, about=["1"], sort="missing", text="The lake house needs towels of your own.")
    looking.conn.execute("INSERT INTO round_matter(round_id, key, number, came, at) VALUES (?, ?, 'x', 'told', ?)",
                         (looking.round, f"fact:{fact}", looking.now[0]))  # fmt: skip
    await looking.end()
    assert looking.sending.send_pending() == 1
    looking.arrive()
    looking.forgotten.sweep()
    assert not out_of_use(looking)
    assert "lake towels" in await looking.asks("show")
    looking.forget(fact)
    looking.forgotten.sweep()
    assert out_of_use(looking)
    assert "lake towels" not in await looking.asks("show")
    assert tuple(looking.conn.execute("SELECT words, why FROM round_question").fetchone()) == (
        "lake towels", "forgotten")  # fmt: skip


async def test_a_question_that_was_refused_has_no_words_to_forget(looking):
    """#1256: it stays as it was noted, whatever becomes of what it was about."""
    fact = looking.fact("The lake house needs its own towels", days_ago=3)
    await looking.begin()
    looking.marks.turned_down(looking.round, "web_search", f"fact:{fact}", "not said")
    await looking.end()
    looking.forget(fact)
    looking.forgotten.sweep()
    assert looking.questions() == [("web_search", None, "refused", "not said")]


async def test_a_plan_that_was_taken_out_takes_the_find_along_within_the_hour(told):
    told.forgotten.sweep()
    told.conn.execute("PRAGMA foreign_keys = OFF")
    told.conn.execute("DELETE FROM item")
    told.now[0] += 1800
    told.forgotten.sweep()
    assert not out_of_use(told)
    told.now[0] += 1800
    told.forgotten.sweep()
    assert out_of_use(told)


async def test_a_find_that_waits_and_is_forgotten_never_goes_out(looking):
    looking.plan("museum with Emil", "2027-01-02", hour="11:00")
    await looking.begin()
    await looking.call("bring", 2, about=["1"], sort="missing", text=TEXT)
    await looking.end()
    looking.forgotten.find("owner", "find:1")
    assert len(tastes(looking)) == 1
    assert looking.sending.send_pending() == 0
    assert looking.texts("find") == []
    assert not looking.conn.execute("SELECT 1 FROM round_matter WHERE came = 'told'").fetchall()  # nobody was told


def test_the_sweep_leaves_the_reason_of_a_find_that_was_dropped(told):
    told.conn.execute("UPDATE find SET state = 'dropped', why = 'held'")
    told.conn.execute("PRAGMA foreign_keys = OFF")
    told.conn.execute("DELETE FROM item")
    told.forgotten.sweep()
    assert told.conn.execute("SELECT why FROM find").fetchone()[0] == "held"


async def test_words_they_have_forgotten_are_no_wish_any_more(looking):
    looking.wants()
    looking.forgotten.words("member", "green tiles")
    assert len(store.wishes(looking.conn, "owner")) == 1
    looking.forgotten.words("owner", "green tiles")
    assert store.wishes(looking.conn, "owner") == []


def test_nothing_is_read_while_nobody_has_had_anything_forgotten(told, monkeypatch):
    told.forgotten.sweep()
    monkeypatch.setattr(told.forgotten, "_gone", lambda row, now: 1 / 0)
    told.forgotten.sweep()


# ---- what their turn is told of it -----------------------------------------------------------------------------------
def test_their_turn_knows_what_a_find_was_about_and_what_they_pressed(told):
    recent = Recent(told.conn, ZONE, clock=told.clock)
    block = recent.block(OWNER)
    assert f"find:1, about i{told.item_id}: {TEXT}" in block
    assert "pressed" not in block
    told.press("Not for me")
    assert f"find:1, about i{told.item_id}, pressed: not for me: {TEXT}" in recent.block(OWNER)
    told.forgotten.find("owner", "find:1")
    assert "find:1" not in recent.block(OWNER)


# ---- a reaction under it (#1255) -------------------------------------------------------------------------------------
UP, DOWN = "\N{THUMBS UP SIGN}", "\N{THUMBS DOWN SIGN}"
THANKS, THINKING = "\N{PERSON WITH FOLDED HANDS}", "\N{THINKING FACE}"


@pytest.fixture
def react(looking):
    """Puts a sign on a message Core sent; what Core made of it."""
    reactions = Reactions(
        looking.conn, looking.messages, {OWNER: "owner", MEMBER: "member"}, EventLog(looking.conn), ZONE,
        clock=looking.clock,
    )  # fmt: skip
    looking.conn.execute("INSERT INTO host_setting(key, value) VALUES ('reactions_told:owner', 't')")
    reactions.on_find = looking.sending.buttons.reacted

    def put(sign, key="find:1"):
        looking.arrive()
        sql = "SELECT telegram_message_id FROM outbound WHERE idempotency_key = ?"
        return reactions.take(OWNER, looking.conn.execute(sql, (key,)).fetchone()[0], OWNER, sign)

    put.reactions = reactions
    return put


def labels(looking, message="find:1"):
    """The buttons under it as they stand in the chat now."""
    sql = (
        "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup' "
        "AND json_extract(payload, '$.message_id') = "
        "(SELECT telegram_message_id FROM outbound WHERE idempotency_key = ?) ORDER BY id DESC LIMIT 1"
    )
    row = looking.conn.execute(sql, (message,)).fetchone()
    if row is None:
        return None
    return [button["text"] for line in json.loads(row[0])["reply_markup"]["inline_keyboard"] for button in line]


def test_a_good_reaction_is_useful_and_the_buttons_stay(told, react):
    assert react(UP) == "applied"
    assert pressed(told) == "useful"
    assert labels(told) is None
    assert told.texts("find_no") == []
    assert react(UP) == "applied"  # handed over twice
    assert told.press("Not for me")  # the tap was made by accident
    assert pressed(told) == "not for me"
    assert react("\N{FIRE}") == "kept"  # and a press is final
    assert pressed(told) == "not for me"


def test_a_bad_reaction_is_not_for_me_with_its_question(told, react):
    assert react(DOWN) == "applied"
    assert pressed(told) == "not for me"
    assert labels(told) == ["Put this down", "Useful", "✓ Not for me"]
    assert not told.press("Useful")
    assert told.texts("find_no")[0][0] == "Got it. What should I not write first about any more?"
    assert react(DOWN) == "applied"
    assert len(told.texts("find_no")) == 1
    assert tastes(told) == []
    assert told.press("Only this")
    assert tastes(told) == [("matter", f"item:{told.item_id}")]
    assert react(UP) == "kept"  # something was chosen: it has its Undo
    assert pressed(told) == "not for me"
    assert told.press("Undo")
    assert react(DOWN) == "kept"
    assert pressed(told) is None


def test_a_good_one_in_place_of_a_bad_one_takes_the_question_back(told, react):
    react(DOWN)
    told.arrive()
    assert react(UP) == "applied"
    assert pressed(told) == "useful"
    assert labels(told) == ["Put this down", "✓ Useful", "Not for me"]
    assert labels(told, "find_no:1") == ["Only this", "Nothing about what is missing"]
    assert not told.press("Only this")
    assert react(DOWN) == "applied"
    assert pressed(told) == "not for me"
    assert labels(told) == ["Put this down", "Useful", "✓ Not for me"]
    assert len(told.texts("find_no")) == 1  # not asked again


def test_a_question_that_has_not_left_never_does(told, react):
    message = told.conn.execute("SELECT telegram_message_id FROM outbound WHERE idempotency_key = 'find:1'").fetchone()
    react(DOWN)
    react.reactions.take(OWNER, message[0], OWNER, UP)  # before Telegram had it
    state = told.conn.execute("SELECT state FROM outbound WHERE idempotency_key = 'find_no:1'").fetchone()[0]
    assert state == "FAILED"


def test_a_press_is_final(told, react):
    told.press("Useful")
    assert react(DOWN) == "kept"
    assert pressed(told) == "useful"
    assert told.texts("find_no") == []


def test_the_button_to_have_it_done_leaves_the_reactions(told, react):
    told.conn.execute("UPDATE button_action SET used_at = 't' WHERE action LIKE 'answer:%'")
    assert react(DOWN) == "applied"


def test_politeness_and_an_unclear_sign_do_nothing_and_keep_what_was_done(told, react):
    assert react(THANKS) == "polite"
    assert react(THINKING) == "kept"
    assert pressed(told) is None
    react(DOWN)
    assert react(THANKS) == "polite"
    assert react(THINKING) == "kept"
    assert pressed(told) == "not for me"
    assert react(UP) == "applied"  # still the reaction's, for nothing was pressed
    assert pressed(told) == "useful"


@pytest.mark.parametrize("change", ["why = 'forgotten'", "sort = 'home town'", "state = 'dropped'",
                                    "person_id = 'member'"])  # fmt: skip
def test_nothing_is_done_under_a_find_that_is_not_theirs_to_judge(told, react, change):
    told.conn.execute(f"UPDATE find SET {change}")
    react(DOWN)
    assert pressed(told) is None
    assert told.texts("find_no") == []


def test_a_reaction_on_a_forgotten_find_is_not_kept(told, react):
    told.forgotten.find("owner", "find:1")
    assert react(UP) == "no message for it"
    assert told.conn.execute("SELECT COUNT(*) FROM reaction").fetchone()[0] == 0


@pytest.mark.parametrize("first", [DOWN, None])
def test_what_they_chose_in_words_is_not_changed_by_a_reaction(told, react, first):
    if first is not None:
        react(first)
    before = pressed(told)
    with transaction(told.conn):
        mute(told.conn, "owner", "matter", f"item:{told.item_id}", 1, told.now[0])  # "do not come back to this"
    assert react(UP) == "kept"
    assert pressed(told) == before
    assert len(told.texts("find_no")) == (first is not None)


def test_after_seven_days_nothing_is_done(told, react):
    told.now[0] += 7 * 86400
    assert react(DOWN) == "kept"
    assert pressed(told) is None


def test_a_fault_costs_this_reaction_alone(told, react, monkeypatch):
    monkeypatch.setattr(told.sending.buttons, "_choices", lambda *_: 1 / 0)
    assert react(DOWN) == "kept"
    assert pressed(told) is None  # all or nothing
    monkeypatch.undo()
    assert react(DOWN) == "applied"


def test_a_find_with_nothing_to_choose_asks_nothing(told, react, monkeypatch):
    monkeypatch.setattr(told.sending.buttons, "_choices", lambda *_: [])
    assert react(DOWN) == "applied"
    assert told.texts("find_no") == []
    assert react(UP) == "applied"
    assert pressed(told) == "useful"
