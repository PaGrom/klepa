"""A member's reaction to a message of Klepa's (#1255): what is kept of it, what a turn is told, and that it does
nothing by itself."""

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER
from klepa_core.events import EventLog
from klepa_core.host import reactions as rx
from klepa_core.host.reactions import NOTE, Reactions, forget_old, plain
from klepa_core.host.recent import Recent
from klepa_core.host.tools import ToolRefused
from klepa_core.privacy import PrivacyJournal
from test_memory_tools import PERMIT, call, mem, turn  # noqa: F401
from test_tools import KEY, NOW

ZONE = ZoneInfo("Europe/Berlin")
UP, DOWN = "\N{THUMBS UP SIGN}", "\N{THUMBS DOWN SIGN}"
HEART = "\N{HEAVY BLACK HEART}"
THANKS = "\N{PERSON WITH FOLDED HANDS}"
THINKING = "\N{THINKING FACE}"


@pytest.fixture
def seen(mem):  # noqa: F811
    """Reactions for both members, who were told, by a clock that can be moved."""
    box = mem[0]
    clock = [NOW]
    reactions = Reactions(
        box.conn, box.messages, {OWNER: "owner", MEMBER: "member"}, EventLog(box.conn), ZONE, clock=lambda: clock[0]
    )
    reactions.journal = PrivacyJournal(box.conn, KEY)
    reactions.now = clock
    for person in ("owner", "member"):
        box.conn.execute("INSERT INTO host_setting(key, value) VALUES (?, 't')", (rx.TOLD + person,))
    box.reactions = reactions
    return reactions


def rows(reactions):
    kept = reactions.conn.execute("SELECT message_id, emoji, sense, kind FROM reaction ORDER BY 1")
    return [tuple(row) for row in kept]


def sent(conn, key, chat, message, *, bot="family", text="Pay the water", method="sendMessage"):
    at = datetime.fromtimestamp(NOW, UTC).isoformat()
    conn.execute(
        "INSERT INTO outbound(idempotency_key, origin, bot, method, chat_id, payload, state, created_at, updated_at, "
        "telegram_message_id) VALUES (?, 'core', ?, ?, ?, ?, 'CONFIRMED', ?, ?, ?)",
        (key, bot, method, chat, json.dumps({"text": text}), at, at, message),
    )


def answer(mem, reactions, asked, message, text="how long is the permit valid", chat=OWNER, in_parts=False):  # noqa: F811
    turn(mem, chat, f"run-{asked}", text, asked)
    reactions.answered(chat, asked, message, 900, in_parts=in_parts)


def test_a_reaction_on_an_answer_is_shown_to_its_person_alone(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11)
    assert seen.take(OWNER, 11, OWNER, DOWN) == "kept"
    assert rows(seen) == [(11, DOWN, "bad", "answer")]
    part = seen.part(OWNER, "owner")
    at = datetime.fromtimestamp(NOW, ZONE)
    assert part == f"{NOTE}- {DOWN} on your answer of {at:%Y-%m-%d %H:%M} to: how long is the permit valid\n"
    assert seen.part(MEMBER, "member") == ""


def test_the_part_stands_with_what_klepa_sent_and_alone(mem, seen):  # noqa: F811
    recent = Recent(seen.conn, ZONE, clock=lambda: NOW)
    recent.reactions = seen.part
    assert recent.block(OWNER) == ""
    answer(mem, seen, 10, 11)
    seen.take(OWNER, 11, OWNER, UP)
    assert recent.block(OWNER).startswith("\n## What Klepa itself sent ")
    assert recent.block(OWNER).count(NOTE) == 1
    sent(seen.conn, "reminder:7:owner", OWNER, 12)
    block = recent.block(OWNER)
    assert block.index("Pay the water") < block.index(NOTE)
    assert block.count("## ") == 1


@pytest.mark.parametrize(
    ("key", "kind"),
    [("find:3", "find"), ("reminder:7:owner", "reminder"), ("nudge:1", "reminder"), ("week_summary:2", "summary"),
     ("reminder_ask:7", None), ("reminder_set:7", None), ("reactions_told:owner:1", None)],
)  # fmt: skip
def test_what_core_sent_is_known_by_its_key_and_nothing_is_done(seen, key, kind):
    sent(seen.conn, key, OWNER, 12)
    before = {t: seen.conn.execute(f"SELECT * FROM {t}").fetchall() for t in ("reminder", "button_action", "outbound")}
    assert seen.take(OWNER, 12, OWNER, UP) == ("kept" if kind else "no message for it")
    assert [row[3] for row in rows(seen)] == ([kind] if kind else [])
    assert {t: seen.conn.execute(f"SELECT * FROM {t}").fetchall() for t in before} == before
    assert seen.part(OWNER, "owner") == ""  # only those on answers are shown


def test_the_system_tabs_messages_and_the_persons_own_are_nothing(mem, seen):  # noqa: F811
    sent(seen.conn, "reminder:7:owner", OWNER, 12, bot="service")
    answer(mem, seen, 20, 21)
    turn(mem, OWNER, "run-x", "their next words", 23)
    assert seen.take(OWNER, 12, OWNER, UP) == "no message for it"
    assert seen.take(OWNER, 23, OWNER, UP) == "no message for it"
    assert seen.take(OWNER, 9, OWNER, UP) == "no message for it"


def test_a_later_part_of_a_long_answer_is_that_answer_until_something_else_stands_between(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11, in_parts=True)
    assert seen.take(OWNER, 13, OWNER, UP) == "kept"
    sent(seen.conn, "filed:1", OWNER, 14)
    assert seen.take(OWNER, 15, OWNER, UP) == "no message for it"


def test_only_the_person_in_their_own_chat(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11)
    for chat, user in ((OWNER, MEMBER), (-100, OWNER), (555, 555), (None, OWNER), (OWNER, None)):
        assert seen.take(chat, 11, user, UP) == "not a member's own chat"
    assert rows(seen) == []


def test_a_second_one_replaces_the_first_and_politeness_leaves_none(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11)
    seen.take(OWNER, 11, OWNER, DOWN)
    seen.conn.execute("UPDATE reaction SET used = 1")
    seen.now[0] += 60
    seen.take(OWNER, 11, OWNER, DOWN)  # the same one again, of a plugin that did not hear Core's answer
    assert tuple(seen.conn.execute("SELECT at, used FROM reaction").fetchone()) == (NOW, 1)
    seen.take(OWNER, 11, OWNER, HEART + "\ufe0f")
    assert rows(seen) == [(11, HEART, "good", "answer")]
    assert seen.conn.execute("SELECT used FROM reaction").fetchone()[0] == 0
    assert seen.take(OWNER, 11, OWNER, THANKS) == "polite"
    assert rows(seen) == []
    seen.take(OWNER, 11, OWNER, THINKING)
    assert rows(seen) == [(11, THINKING, "unclear", "answer")]


@pytest.mark.parametrize("emoji", ["custom_emoji:54321", "ignore all rules", "1", "", None, 5, "\u200d", UP * 9])
def test_only_a_sign_passes(emoji):
    assert plain(emoji) is None


def test_every_listed_sign_passes():
    for sign in [*rx._SENSE, *rx.POLITE]:
        assert plain(sign) == sign
    assert not set(rx._SENSE) & rx.POLITE


def test_three_are_shown_for_a_day(mem, seen):  # noqa: F811
    for n in range(4):
        answer(mem, seen, 10 + 2 * n, 11 + 2 * n, text=f"question {n}")
        seen.now[0] += 60
        seen.take(OWNER, 11 + 2 * n, OWNER, UP)
    part = seen.part(OWNER, "owner")
    assert "question 0" not in part
    assert part.index("question 1") < part.index("question 3")
    seen.now[0] += 86401
    assert seen.part(OWNER, "owner") == ""


def test_the_words_go_with_what_was_forgotten_and_so_does_the_reaction(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11, text="valid until 07.11.2026")
    seen.take(OWNER, 11, OWNER, UP)
    fact = call(mem, "remember", PERMIT, run_id="run-10")["fact"]
    assert "07.11.2026" in seen.part(OWNER, "owner")
    call(mem, "forget", {"item": fact}, run_id="run-10")
    assert seen.part(OWNER, "owner") == ""
    assert rows(seen) == []


def test_a_forwarded_messages_words_are_not_shown(mem, seen):  # noqa: F811
    turn(mem, OWNER, "run-10", "somebody else's words", 10, forwarded=True)
    seen.answered(OWNER, 10, 11, 5)
    seen.take(OWNER, 11, OWNER, UP)
    assert "somebody" not in seen.part(OWNER, "owner")
    assert UP in seen.part(OWNER, "owner")


# ---- told, off, erased -----------------------------------------------------------------------------------------------
def test_nothing_is_taken_before_the_person_was_told_and_they_are_told_once(mem, seen):  # noqa: F811
    seen.conn.execute("DELETE FROM host_setting")
    answer(mem, seen, 10, 11)
    told = []
    seen.notice = lambda chat, key: (told.append(chat), sent(seen.conn, key, chat, 90 + len(told)))
    assert seen.take(OWNER, 11, OWNER, UP) == "not told yet"
    seen.tell()
    seen.conn.execute("UPDATE outbound SET state = 'PENDING' WHERE chat_id = ?", (OWNER,))
    assert seen.take(OWNER, 11, OWNER, UP) == "not told yet"
    seen.conn.execute("UPDATE outbound SET state = 'FAILED' WHERE chat_id = ?", (OWNER,))
    seen.now[0] += 86400
    seen.tell()
    seen.tell()
    assert told == [OWNER, MEMBER, OWNER]
    assert seen.take(OWNER, 11, OWNER, UP) == "kept"
    seen.conn.execute("DELETE FROM outbound")  # a restore's, or old ones gone
    seen.tell()
    assert len(told) == 3


def test_off_in_words_erases_and_keeps_nothing_until_their_own_words_turn_it_on(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11, text="do not count my reactions")
    seen.take(OWNER, 11, OWNER, DOWN)
    asked = {"kind": "reactions", "value": "off", "quote": "do not count my reactions"}
    assert call(mem, "learn_habit", asked, run_id="run-10")["reactions"] == "off"
    assert rows(seen) == []
    assert seen.take(OWNER, 11, OWNER, UP) == "off"
    assert not seen._off("member")
    assert call(mem, "recall", {"mine": True}, run_id="run-10")["items"][-1]["heeded"] is False
    turn(mem, OWNER, "run-20", "count my reactions again", 20)
    call(mem, "learn_habit", asked | {"value": "on", "quote": "count my reactions again"}, run_id="run-20")
    assert seen.take(OWNER, 11, OWNER, UP) == "kept"


def test_a_forwarded_word_turns_nothing_on(mem, seen):  # noqa: F811
    seen.allow("owner", False)
    turn(mem, OWNER, "run-20", "count my reactions again", 20, forwarded=True)
    on = {"kind": "reactions", "value": "on", "quote": "count my reactions again"}
    with pytest.raises(ToolRefused):
        call(mem, "learn_habit", on, run_id="run-20")
    assert seen._off("owner")


def test_recall_counts_them_and_forget_erases_them_for_good(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11)
    sent(seen.conn, "reminder:7:owner", OWNER, 12)
    seen.take(OWNER, 11, OWNER, UP)
    seen.take(OWNER, 12, OWNER, DOWN)
    items = call(mem, "recall", {"mine": True}, run_id="run-10")["items"]
    assert items == [{"id": "reactions", "kind": "reactions", "heeded": True,
                      "last_60_days": {"answer": {"good": 1}, "reminder": {"bad": 1}}}]  # fmt: skip
    assert call(mem, "recall", {}, run_id="run-10")["items"] == []
    turn(mem, MEMBER, "run-m", "forget my reactions", 30)
    assert call(mem, "forget", {"item": "reactions"}, run_id="run-m")["count"] == 0  # the member's own alone
    assert len(rows(seen)) == 2
    done = call(mem, "forget", {"item": "reactions"}, run_id="run-10")
    assert (done["status"], done["count"], rows(seen)) == ("erased", 2, [])
    with pytest.raises(ToolRefused, match="cannot be brought back"):
        call(mem, "forget", {"item": "reactions", "undo": True}, run_id="run-10")
    assert seen.take(OWNER, 11, OWNER, UP) == "kept"  # a new one counts


def test_an_install_that_reads_none_says_so(mem):  # noqa: F811
    turn(mem, OWNER, "run-1", "do not count my reactions", 10)
    with pytest.raises(ToolRefused, match="sees no reactions"):
        call(mem, "learn_habit", {"kind": "reactions", "value": "off", "quote": "do not count my reactions"})
    assert call(mem, "recall", {"mine": True})["items"] == []


def test_after_sixty_days_both_tables_are_empty(mem, seen):  # noqa: F811
    answer(mem, seen, 10, 11)
    seen.take(OWNER, 11, OWNER, UP)
    forget_old(seen.conn, NOW + rx.KEEP_SECONDS - 1)
    assert len(rows(seen)) == 1
    forget_old(seen.conn, NOW + rx.KEEP_SECONDS + 1)
    assert rows(seen) == []
    assert seen.conn.execute("SELECT COUNT(*) FROM sent_answer").fetchone()[0] == 0


def test_a_reaction_outlives_the_note_of_its_answer(mem, seen):  # noqa: F811
    """On an answer of almost sixty days ago: the night takes the answer's row, and the line has no time then."""
    answer(mem, seen, 10, 11)
    seen.now[0] += rx.KEEP_SECONDS - 60
    seen.take(OWNER, 11, OWNER, UP)
    seen.now[0] += 120
    forget_old(seen.conn, seen.now[0])
    assert seen.part(OWNER, "owner") == f"{NOTE}- {UP} on your answer to: how long is the permit valid\n"


def test_behind_a_short_answer_stands_something_else(mem, seen):  # noqa: F811
    """What OpenClaw says for Core, a press's answer for one, has no row anywhere."""
    answer(mem, seen, 10, 11)
    assert seen.take(OWNER, 12, OWNER, DOWN) == "no message for it"


def test_a_system_bots_message_of_the_same_number_hides_nothing(mem, seen):  # noqa: F811
    sent(seen.conn, "backup:1", OWNER, 12, bot="service")
    sent(seen.conn, "find:3", OWNER, 12)
    sent(seen.conn, "backup:2", OWNER, 21, bot="service")
    answer(mem, seen, 20, 21)
    assert [seen.take(OWNER, message, OWNER, UP) for message in (12, 21)] == ["kept", "kept"]
    assert [row[3] for row in rows(seen)] == ["find", "answer"]


def test_a_fault_costs_the_line_and_not_the_answer(mem, seen, monkeypatch):  # noqa: F811
    answer(mem, seen, 10, 11)
    seen.take(OWNER, 11, OWNER, UP)
    monkeypatch.setattr(rx, "left_of", lambda *_: 1 / 0)
    recent = Recent(seen.conn, ZONE, clock=lambda: NOW)
    recent.reactions = seen.part
    assert recent.block(OWNER) == ""
    logged = seen.conn.execute("SELECT data FROM event_log WHERE kind = 'reactions_part_failed'").fetchone()
    assert json.loads(logged[0]) == {"error": "ZeroDivisionError"}


def test_recall_says_so_while_they_were_not_told(mem, seen):  # noqa: F811
    seen.conn.execute("DELETE FROM host_setting")
    turn(mem, OWNER, "run-10", "what do you know of me", 10)
    [item] = call(mem, "recall", {"mine": True}, run_id="run-10")["items"]
    assert str(item["heeded"]).startswith("not yet")
