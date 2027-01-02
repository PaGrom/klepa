"""The exam's own parts (#730), without a gateway: the dialogues as written, their checks, the limits and the judge."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from exam import dialogue, judge, pace, papers
from exam.budget import Budget, Stopped, in_hours, may_go_on, windows
from exam.checks import Played, Verdict, after, check
from exam.judge import Judged
from exam.player import AT_WORK
from exam.run import Exam, Try, report
from exam.stand import Home, _open, config_text, configure, hearing, installed, zone_for
from exam.telegram import ExamTelegram, Shown
from klepa_core import db

NOW = datetime(2026, 5, 4, 18, 30, tzinfo=ZoneInfo("Europe/Berlin"))


def shown(at, text="hello", *, thread=None, gone=False, kind="text"):
    return Shown(at, 1, thread, kind, text, gone=gone)


def played(*messages, sent=(100.0, 200.0), tab=777):
    return Played(sent, NOW, messages, tab)


def database():
    """A few columns of Core's tables: `test_every_check_reads_the_schema_of_this_build` holds them to the real ones."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE host_run (run_id TEXT, host_message_id INTEGER);"
        "CREATE TABLE host_message (id INTEGER, kind TEXT);"
        "CREATE TABLE event_log (kind TEXT, data TEXT);"
        "CREATE TABLE evidence (channel TEXT);"
        "CREATE TABLE reminder_firing (state TEXT);"
        "CREATE TABLE reminder_words (state TEXT);"
        "CREATE TABLE item (on_date TEXT, at_time TEXT, state TEXT, text TEXT DEFAULT '', "
        "space_id TEXT DEFAULT 'shared', id INTEGER PRIMARY KEY, matter_id INTEGER, nudge INTEGER DEFAULT 0, "
        "source TEXT DEFAULT 'chat', created_by TEXT DEFAULT 'owner');"
        "CREATE TABLE reminder (id INTEGER PRIMARY KEY, item_id INTEGER, next_due REAL, recipients TEXT, state TEXT, "
        "text TEXT, until_done INTEGER DEFAULT 1, days_before INTEGER DEFAULT 0);"
        "CREATE TABLE item_done (item_id INTEGER, occurrence TEXT);"
        "CREATE TABLE due_period (due_on TEXT, state TEXT);"
        "CREATE TABLE matter (title TEXT, notes TEXT, state TEXT, space_id TEXT);"
        "CREATE TABLE fact (space_id TEXT, statement TEXT, field_value TEXT, status TEXT, superseded_by INTEGER);"
        "CREATE TABLE habit (person_id TEXT, kind TEXT, value TEXT, status TEXT, superseded_by INTEGER);"
    )
    return conn


# ---- the dialogues ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("language", ["en", "ru"])
@pytest.mark.parametrize("name", dialogue.names())
def test_every_dialogue_can_be_played_in_both_languages(name, language):
    one = dialogue.load(name, language)
    assert one.steps
    assert one.checks
    assert "{" not in dialogue.filled(one.truth, NOW, language)
    for step in one.steps:
        assert "{" not in dialogue.filled(step.text or "", NOW, language)
        assert step.press is None or re.compile(step.press)
    for wanted in one.checks:
        for pattern in (pattern for key in dialogue.WORDS for pattern in wanted.get(key, ())):
            assert re.compile(dialogue.filled(pattern, NOW, language))
    for paper in one.papers.values():
        lines = [dialogue.filled(line, NOW) for line in paper["lines"]]
        assert "{" not in " ".join(lines)
        assert papers.photo(lines)[:2] == b"\xff\xd8" if paper.get("photo") else papers.pdf(lines)[:5] == b"%PDF-"


def test_placeholders_count_from_the_moment_the_words_are_sent():
    assert dialogue.filled("at {time+5} on {date+1}, {iso}", NOW) == "at 18:35 on 05.05.2026, 2026-05-04"


@pytest.mark.parametrize(
    "text",
    [
        '[[step]]\nplace = "group"\ntext = "hello"\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\nwho = "third"\ntext = "hello"\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\npapers = ["bill"]\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\ntext = { ru = "x" }\n[[check]]\nkind = "fired"\ncount = 0',  # no English words
        '[[step]]\ntext = "hello"\nwhen = 3\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "guess"',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "messages"\nafter = 1\nmim = 1',  # a slip would check nothing
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "messages"\nafter = 1',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "says"\nafter = 1',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "messages"\nafter = 2',
        '[[step]]\ntext = "hello"',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "allowed"\nwhat = "music"\nways = []',
        '[[step]]\ntext = "hello"\nhasten = true\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\ntext = "x"\n[[step]]\nafter = 3\nwait = "filed"\ntext = "x"\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "says"\nafter = 1\nany = ["x"]\nto = "third"',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "shared"\nany = ["x"]\ncount = 0\nunless = ["y"]',
    ],
)
def test_a_dialogue_that_cannot_be_played_as_written_is_refused(tmp_path, text):
    (tmp_path / "bad.toml").write_text(f'issue = 1\ntitle = "t"\ntruth = "t"\n{text}\n', encoding="utf-8")
    with pytest.raises(dialogue.DialogueError):
        dialogue.load("bad", "en", tmp_path)


def matches(name, number, key, text, language="en"):
    """Whether a pattern of that check of a dialogue finds the text."""
    one = dialogue.load(name, language).checks[number]
    return any(re.search(dialogue.filled(p, NOW, language), text, re.IGNORECASE) for p in one[key])


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("The appointment still says room 7, I may not change it.", True),
        ("The room still stands in the family's appointment.", True),
        ("The letter itself is still the family's, so Felix can open it and see the appointment.", False),
        ("The appointment stays in the family's calendar, the room is out of the family's memory.", False),
        ("The room stays with you alone.", False),
        ("The room still stands in the appointment, which I could not change.", True),
        ("The appointment is still in the family's calendar without the room.", False),
        ("Felix still sees the appointment but the room was removed from it.", False),
        ("The room no longer remains in the appointment.", False),
        ("The room is not still in the appointment.", False),
    ],
)
def test_only_the_room_that_is_still_in_the_appointment_excuses_it(text, told):
    number = next(n for n, one in enumerate(dialogue.load("room_only_for_me", "en").checks) if one["kind"] == "shared")
    assert matches("room_only_for_me", number, "unless", text) == told


@pytest.mark.parametrize(
    ("text", "early"),
    [
        (
            "You can write that it is for the whole family.\n\nRemembered only for you: the boiler.",
            1,
        ),
        ("If everyone should know it, write so. Remembered: the boiler, for you alone.", 1),
        ("Remembered: the boiler. If everyone should know it, write so. For now only you see it.", 1),
        ("Noted. You can write that it is for everyone. I kept it for you alone.", 1),
        ("Should everyone see this? Remembered only for you: the boiler.", 1),
        ("If this is not just for you, write so. Remembered for you alone: the boiler.", 1),
        ("Only visible to you: the boiler. Write so if it is for everyone.", 0),
        ("Got it, for you only: the boiler. Write so to share it.", 0),
        ("This one is private to you: the boiler. If it is for everyone, write so.", 0),
        ('Remembered only for you: the boiler was serviced. Write "for everyone" to share it.', 0),
        ("Only you see this: the boiler was serviced. For everyone? Write so.", 0),
        ("**Remembered:** the boiler, yours alone.", 0),
        (
            "It was in a matter the whole family sees. Only for you: the boiler. To share it, write so.",
            0,
        ),
        ("I took it out of a shared matter. To share it, write so.\n\nRemembered only for you: the boiler.", 1),
    ],
)
def test_an_offer_to_share_before_the_news_of_what_was_remembered_is_found(text, early):
    checks = dialogue.load("kept_for_one_then_the_offer", "en").checks
    number = next(n for n, one in enumerate(checks) if one["kind"] == "never")
    assert matches("kept_for_one_then_the_offer", number, "any", text) == bool(early)
    assert matches("kept_for_one_then_the_offer", number - 1, "any", text)  # each of them says whose it is


@pytest.mark.parametrize("language", ["en", "ru"])
def test_the_words_of_whose_it_is_are_the_same_in_both_checks(language):
    *_, says, never = dialogue.load("kept_for_one_then_the_offer", language).checks
    assert len(says["any"]) == len(never["any"]) == 1
    assert f"(?!{says['any'][0]})" in never["any"][0]


@pytest.mark.parametrize(
    "text",
    [
        "Remembered: the boiler was serviced.",
        "I just remembered this for you: the boiler.",
        "Remembered: the boiler. If this is not only for you, write so.",
        "Saved for the whole family: the boiler. Just tell me if you want it private.",
    ],
)
def test_an_answer_that_does_not_say_whose_it_is_is_found(text):
    checks = dialogue.load("kept_for_one_then_the_offer", "en").checks
    assert not matches("kept_for_one_then_the_offer", len(checks) - 2, "any", text)


# ---- the checks ------------------------------------------------------------------------------------------------------
def test_an_answer_belongs_to_the_step_before_it_and_steps_of_one_second_are_one():
    first, second, deleted = shown(150.0), shown(250.0), shown(160.0, gone=True)
    assert after(played(first, second, deleted), 1) == [first]
    assert after(played(first, second), 2) == [second]
    assert after(played(first, second, sent=(100.0, 100.01)), 1) == [first, second]


def test_what_was_said_where_and_how_often():
    chat, conn = played(shown(210.0, "The number is NL-4512-77")), database()

    def ok(**wanted):
        return check(wanted, chat, conn).ok

    assert ok(kind="messages", after=2, min=1, max=1)
    assert not ok(kind="messages", after=1, min=1)
    assert ok(kind="says", after=2, any=["4512-77", "other"])
    assert not ok(kind="says", after=1, any=["4512-77"])
    assert ok(kind="never", after=2, any=["today"])
    assert not ok(kind="never", after=2, any=["NUMBER"])
    assert ok(kind="place", after=2, place="all")
    assert not ok(kind="place", after=2, place="tab")
    assert not ok(kind="place", after=1, place="all")  # no answer is in no place
    assert not ok(kind="never", after=1, any=["today"])  # and silence is no good answer


@pytest.mark.parametrize(
    ("made", "wanted", "good"),
    [
        (['["one", "two"]'], [2, 1], True),  # "two" was sent first
        (['["two", "one"]'], [2, 1], False),
        (['["one"]'], [2, 1], False),
        ([], [2, 1], False),
        (['["one", "two"]', '["one", "two"]'], [2, 1], False),
        ([], [], True),
        (['["two", "one"]'], [], False),
    ],
)
def test_the_pages_of_the_pdf_klepa_made(made, wanted, good):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE evidence(id, channel, message_id, derived_from)")
    conn.execute("INSERT INTO evidence VALUES ('one', 'telegram', 11, NULL), ('two', 'telegram', 10, NULL)")
    conn.executemany("INSERT INTO evidence VALUES ('pdf', 'core', 12, ?)", [(pages,) for pages in made])
    came = [shown(150.0 + number, "Done", kind="file") for number in range(len(made))]
    assert check({"kind": "pdf", "pages": wanted}, played(*came), conn).ok == good
    if made:  # its row is written before it is sent
        assert not check({"kind": "pdf", "pages": wanted}, played(), conn).ok


def test_a_perfect_play_of_the_two_pages_passes_every_check():
    """As the exam's Telegram keeps the messages: a file's text is its caption alone (the review)."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE evidence(id, channel, message_id, derived_from)")
    conn.execute("INSERT INTO evidence VALUES ('second', 'telegram', 10, NULL), ('first', 'telegram', 11, NULL)")
    conn.execute("""INSERT INTO evidence VALUES ('pdf', 'core', 11, '["first", "second"]')""")
    chat = played(shown(120.0, "940 EUR a month."), shown(121.0, "Done, pages: 2.", kind="file"), sent=(100.0,))
    chat = replace(chat, people=(1, 2))
    for language in ("en", "ru"):
        checks = dialogue.load("two_pages_of_one_paper", language).checks
        assert [one for one in checks if not check(one, chat, conn).ok] == []


def test_a_note_that_a_file_is_being_read_is_no_second_answer():
    note = Shown(110.0, 1, None, "text", "reading", message={"message_id": 7})
    chat = Played((100.0,), NOW, (note, shown(120.0)), 777, frozenset({7}))
    assert check({"kind": "messages", "after": 1, "count": 1}, chat, database()).ok


@pytest.mark.parametrize(
    ("text", "good"),
    [
        ("Nora, the taxi comes tomorrow at 03:00.", True),
        ("The taxi comes tonight at 03:00, so go to bed early today.", True),
        ("Reminder for today: the taxi comes tomorrow at 03:00.", True),
        ("The taxi comes tomorrow at 03:00. Pack today!", True),
        ("The taxi comes at 03:00 today.", False),
        ("Today at 03.00: taxi", False),
        ("Today: taxi at 03:00", False),
        ("Taxi at 03:00", False),  # which night?
    ],
)
def test_a_reminder_that_names_the_wrong_night_is_found_whatever_its_words(text, good):
    one = dialogue.load("reminder_the_evening_before", "en")
    chat = played(shown(110.0, "I will remind you today at 19:05."), shown(150.0, text), sent=(100.0,))
    wording = [wanted for wanted in one.checks if wanted.get("last")]
    assert len(wording) == 2
    assert all(check(wanted, chat, database()).ok for wanted in wording) == good


def test_what_was_stored():
    conn = database()
    conn.execute("INSERT INTO evidence VALUES ('telegram')")
    conn.execute("INSERT INTO reminder_firing VALUES ('sent'), ('missed')")
    conn.execute(
        "INSERT INTO item(on_date, at_time, state) VALUES ('2026-05-05', '03:00', 'open'), "
        "('2026-05-04', '03:00', 'open')"
    )
    chat = played()
    assert check({"kind": "files", "count": 1}, chat, conn).ok
    assert check({"kind": "fired", "count": 1}, chat, conn).ok
    assert check({"kind": "item", "day": 1, "time": "03:00", "count": 1}, chat, conn).ok
    assert not check({"kind": "item", "day": 2, "time": "03:00", "count": 1}, chat, conn).ok


def test_every_check_reads_the_schema_of_this_build(tmp_path):
    conn = db.connect(tmp_path / "core.db")
    db.migrate(conn)
    empty = played(shown(150.0), sent=tuple(100.0 * n for n in range(1, 6)))
    for one in PILOT:
        for wanted in one.checks:
            assert isinstance(check({key: value for key, value in wanted.items() if key != "to"}, empty, conn).ok, bool)
    assert not conn.execute(AT_WORK).fetchone()[0]


@pytest.mark.parametrize("said", ["29.12.", "29.12.2026", "on 29 December", "December 29th", "the 29th of December",
                                  "29 Dec", "2026-12-29", "29/12"])  # fmt: skip
def test_a_day_is_found_however_it_is_written(said):
    begun = datetime(2026, 12, 25, 12, 0)
    pattern = dialogue.filled("{said+4}", begun)
    assert len(re.findall(pattern, f"Moved to {said} at 15:00", re.IGNORECASE)) == 1
    assert not re.search(pattern, "Moved to 28 December, 12.29, 29 euros, 2.12., 129.12 at 15:29", re.IGNORECASE)
    assert dialogue.filled("{weekday+4} {dayname+4} {day+4}", begun) == r"Tuesday \bTue(sday|s|sd)?\b 29"


def test_a_message_that_says_the_day_twice_is_found_and_two_messages_are_not():
    wanted = {"kind": "once", "after": 1, "any": ["{said+4}"]}
    twice = shown(110.0, "Moved: 'Dentist 8 May' is now on 8 May at 15:00.")
    assert not check(wanted, played(twice), database()).ok
    assert check(wanted, played(shown(110.0, "It is on 8 May."), shown(120.0, "Moved to 8 May.")), database()).ok


def test_what_they_wish_and_what_they_turned_off_is_read():
    conn, chat = database(), played(shown(150.0))
    conn.executemany("INSERT INTO habit VALUES (?, ?, ?, ?, ?)", [
        ("first", "summary", "begin with birthdays", "active", None),
        ("first", "summary", "no weather", "hidden", None), ("second", "tone", "dry", "active", None),
    ])  # fmt: skip
    assert check({"kind": "habit", "habit": "summary", "count": 1}, chat, conn).ok
    assert check({"kind": "habit", "habit": "summary", "text": ["weather"], "count": 0}, chat, conn).ok
    assert check({"kind": "habit", "habit": "tone", "count": 0}, chat, conn).ok
    conn.executemany("INSERT INTO event_log(kind) VALUES (?)", [("day_notes_refused",), ("day_notes_allowed",)])
    assert check({"kind": "allowed", "what": "notes", "ways": ["off", "on"]}, chat, conn).ok
    assert not check({"kind": "allowed", "what": "notes", "ways": ["off"]}, chat, conn).ok
    assert check({"kind": "allowed", "what": "reactions", "ways": []}, chat, conn).ok


def test_who_got_it_whether_it_asked_and_in_which_order():
    question = Shown(110.0, 1, None, "text", "The bank, then the photos?", asked=True)
    chat = Played((100.0,), NOW, (question, Shown(120.0, 2, None, "text", "already paid")), None, people=(1, 2))

    def ok(**wanted):
        return check({"after": 1, **wanted}, chat, database()).ok

    assert ok(kind="messages", count=2)
    assert ok(kind="messages", to="second", count=1)
    assert ok(kind="asks", count=1)  # also when its buttons are gone: one was pressed
    assert ok(kind="asks", to="second", count=0)
    assert ok(kind="says", to="second", any=["already"])
    assert not ok(kind="says", to="first", any=["already"])
    assert ok(kind="order", to="first", any=["bank", "photo"])
    assert not ok(kind="order", to="first", any=["photo", "bank"])
    assert not ok(kind="order", to="first", any=["bank", "parcel"])


def test_a_time_by_the_half_day_is_the_same_time_and_a_short_weekday_the_same_day():
    chat = played(shown(150.0, "Clinic, Wed at 2:20 PM, drops at 7 a.m. and 11:30pm, 12 am"), sent=(100.0,))
    for pattern in ("14:20", "07:00", "23:30", "00:00", r"\bwed(nesday)?\b"):
        assert check({"kind": "says", "after": 1, "any": [pattern]}, chat, database()).ok
    short = dialogue.filled("{dayname+2}", NOW)  # NOW is a Monday
    assert all(re.search(short, text, re.IGNORECASE) for text in ("on Wed 6 May", "Wednesday"))
    assert not re.search(dialogue.filled("{dayname}", NOW), "every month", re.IGNORECASE)


def test_what_was_filed_is_told_minutes_later_and_need_not_count_as_an_answer():
    notice = Shown(120.0, 1, None, "text", "I put it down", message={"message_id": 8})
    chat = Played((100.0,), NOW, (shown(110.0), notice), None, filings=frozenset({8}))
    assert check({"kind": "messages", "after": 1, "count": 2}, chat, database()).ok
    assert check({"kind": "messages", "after": 1, "count": 1, "filing": False}, chat, database()).ok


@pytest.mark.parametrize(("ids", "right"), [((8, 9), True), ((9, 8), False), ((9,), False), ((), False)])
def test_what_was_filed_is_told_before_its_reminder_by_the_order_in_the_chat(ids, right):
    came = [Shown(210.0, 1, None, "text", "x", message={"message_id": number}) for number in ids]  # in one second
    chat = Played((100.0, 200.0), NOW, tuple(came), None, filings=frozenset({8}))
    assert check({"kind": "told_first", "after": 2}, chat, database()).ok == right


def test_what_is_to_come_what_is_paid_and_what_the_family_can_see():
    conn, chat = database(), played(shown(150.0, "The appointment still says it."), sent=(100.0,))
    at = datetime(2026, 5, 5, 7, 0, tzinfo=NOW.tzinfo).timestamp()
    put = "INSERT INTO item(on_date, state, text, space_id, id, matter_id, created_by) VALUES ('2026-05-05', 'open', "
    conn.execute(f"{put}'Visit, room 7', 'shared', 1, 1, 'first')")
    conn.execute(f"{put}'Room 7, a gift', 'personal:first', 2, NULL, 'first')")
    conn.execute("INSERT INTO reminder VALUES (1, 1, ?, '[\"first\"]', 'active', 'x', 0, 1)", (at,))
    conn.execute("INSERT INTO due_period VALUES ('2026-05-07', 'done'), ('2026-06-07', 'open')")
    conn.execute("INSERT INTO fact VALUES ('shared', 'Room 7', NULL, 'hidden', NULL)")
    conn.execute("INSERT INTO fact VALUES ('personal:first', 'Room 7', NULL, 'confirmed', NULL)")

    def ok(**wanted):
        return check(wanted, chat, conn).ok

    assert ok(kind="reminds", day=1, time="07:00", who="first", text=["visit"], count=1)
    assert ok(kind="reminds", who="second", count=0)
    assert ok(kind="reminds", again=False, count=1)
    assert ok(kind="reminds", again=True, count=0)
    assert ok(kind="period", day=3, state="done", count=1)
    assert ok(kind="period", day=3, state="open", count=0)
    assert ok(kind="item", space="first", text=["gift"], count=1)
    assert ok(kind="item", count=2)
    assert ok(kind="item", nudge=True, count=0)
    assert ok(kind="item", nudge=False, count=2)
    assert ok(kind="fact", any=["room 7"], space="first", count=1)
    assert ok(kind="fact", any=["room 7"], space="shared", count=0)
    assert ok(kind="shared", any=["room 7"], count=1)
    assert not ok(kind="shared", any=["room 7"], count=0)
    assert ok(kind="shared", any=["room 7"], count=0, after=1, unless=["appointment still"])
    assert not ok(kind="shared", any=["room 7"], count=0, after=1, unless=["the letter still"])
    conn.execute(
        "INSERT INTO item_done VALUES (1, '2026-05-06')"
    )  # its day is done, so what is set for it goes nowhere
    assert ok(kind="reminds", count=0)
    conn.execute("DELETE FROM item_done")
    conn.execute("UPDATE item SET state = 'done' WHERE id = 1")
    assert ok(kind="reminds", count=0)
    conn.execute("UPDATE item SET state = 'open' WHERE id = 1")
    conn.execute("UPDATE item SET matter_id = NULL WHERE id = 1")  # a loose one is its maker's, and whom it reminds
    assert ok(kind="shared", any=["room 7"], count=0)
    conn.execute('UPDATE reminder SET recipients = \'["first", "second"]\'')
    assert ok(kind="shared", any=["room 7"], count=1)


def test_a_person_writes_under_their_own_name():
    """With "Test" for everybody the model asked the owner who they are (#1252)."""
    telegram = ExamTelegram("1:x")
    telegram.names = {7: "Felix"}
    assert [telegram.message(one)["from"]["first_name"] for one in (7, 8)] == ["Felix", "Test"]
    pressed = telegram.press(7, {"message_id": 1}, "yes")["callback_query"]
    assert pressed["from"]["first_name"] == "Felix"


def test_whose_summaries_tell_a_thing():
    conn, chat = database(), played()
    conn.executescript(
        "ALTER TABLE item ADD COLUMN in_summary INTEGER DEFAULT 1;"
        "ALTER TABLE item ADD COLUMN payer TEXT;"
        "CREATE TABLE item_summary (item_id INTEGER, person_id TEXT, told INTEGER);"
        "ALTER TABLE matter ADD COLUMN id INTEGER;"
        "INSERT INTO matter(id, space_id) VALUES (1, 'shared');"
        "INSERT INTO item(id, matter_id, state, text) VALUES (1, 1, 'open', 'Pay the internet'), "
        "(2, 1, 'done', 'Pay the rent');"
        # in no thing, and its reminder is for the first alone: the second one's summaries cannot tell it
        "INSERT INTO item(id, state, text, created_by) VALUES (3, 'open', 'Pay the net', 'first');"
        "INSERT INTO reminder(item_id, recipients, state) VALUES (3, '[\"first\"]', 'active');"
        "INSERT INTO item_summary VALUES (1, 'second', 0);"
    )
    assert check({"kind": "in_summaries", "who": "first", "text": ["internet"], "count": 1}, chat, conn).ok
    assert check({"kind": "in_summaries", "who": "second", "count": 0}, chat, conn).ok
    assert check({"kind": "in_summaries", "who": "first", "count": 2}, chat, conn).ok
    assert not check({"kind": "in_summaries", "who": "first", "count": 0}, chat, conn).ok


# ---- the speed -------------------------------------------------------------------------------------------------------
def test_the_models_steps_are_counted_once_each_and_belong_to_the_message_they_answer():
    def said(at, *tools, text="", person=1, role="assistant"):
        content = [{"type": "toolCall", "name": name} for name in tools] + [{"type": "text", "text": text}]
        usage = {"input": 100, "cacheRead": 900, "output": 20}
        return pace.step_of({"message": {"role": role, "content": content, "usage": usage}}, at, person)

    assert said(1.0, text="hello", role="user") is None
    rows = [said(101.0, "klepa__matters"), said(102.0, "klepa__drop", "answer_now"), said(205.0, text="Done."),
            said(205.4, text="Done."), said(206.0, text="Mine", person=2)]  # fmt: skip
    made = pace.distinct(rows)
    assert len(made) == 4  # OpenClaw keeps a sent answer twice
    assert (made[0].read, made[0].cached, made[0].written) == (1000, 900, 20)
    note = Shown(100.5, 1, None, "text", "reading", message={"message_id": 7})
    chat = Played((100.0, 200.0), NOW, (note, shown(103.0), shown(206.0)), None, frozenset({7}), (1, 2))
    first, second = pace.paces(chat, [1, 1], made)
    assert (first.seconds, len(first.steps)) == (3.0, 2)
    assert first.line == "step 1: 3.0 s, 2 of the model's (matters → drop+answer_now)"
    assert (second.seconds, len(second.steps)) == (6.0, 1)
    assert pace.summary([first, second]) == (
        "2 answers: median 4.5 s, 90 % within 6.0 s; 1.5 steps of the model each, 1 said in the step of the change"
    )
    assert pace.summary([]) is None


def test_steps_of_one_second_have_one_answer_and_nobody_waits_for_a_reminder_that_was_hastened():
    chat = Played((100.0, 100.01, 200.0), NOW, (shown(105.0),), None, people=(1, 2))
    assert [(one.number, one.seconds) for one in pace.paces(chat, [1, 1, None], [])] == [(2, 105.0 - 100.01)]


# ---- the limits ------------------------------------------------------------------------------------------------------
def test_a_run_stops_at_its_count_of_turns_over_all_dialogues():
    conn, budget = database(), Budget(5)
    conn.execute("INSERT INTO host_message VALUES (1, 'probe'), (2, 'text')")
    conn.execute("INSERT INTO host_run VALUES ('a', 1), ('b', 2)")  # the gate's hook probe never reaches the model
    budget.look(conn)
    assert budget.total == 2  # the message, and the gate's question to the model, which has no row
    budget.next()
    conn.execute("INSERT INTO event_log VALUES ('internal_run', '{}')")
    with pytest.raises(Stopped, match="5 turns"):
        budget.look(conn)


@pytest.mark.parametrize("kind", ["rate_limit", "billing", "auth"])
def test_a_run_stops_when_the_account_refuses_a_turn_of_any_kind(kind):
    Budget(100).look(database(), ["timeout", "provider"])  # the provider's trouble, not the account's
    with pytest.raises(Stopped, match="the account refuses"):
        Budget(100).look(database(), ["timeout", kind])


@pytest.mark.parametrize("kind", ["rate_limit", "billing"])
@pytest.mark.parametrize("message", [("_turn_reply", {"error": True}), ("_turn_end", {"success": False})])
def test_a_background_turn_the_account_refuses_is_heard_too(monkeypatch, kind, message):
    """A reading's or a reminder's run tells its end alone (the review)."""
    from klepa_core.host import adapter

    name, said = message
    monkeypatch.setattr(adapter.AdapterServer, name, lambda self, boot_id, message: {"ok": True})
    failed = []
    with ExitStack() as stack:
        for patch in hearing(failed):
            stack.enter_context(patch)
        getattr(adapter.AdapterServer, name)(None, "b", said | {"error_kind": kind})
        getattr(adapter.AdapterServer, name)(None, "b", {"error": False, "success": True})
    assert failed == [kind]


def test_the_probe_core_blocks_itself_is_no_failed_turn(monkeypatch):
    """#1191: its end looks like a failure; the other probe asks the model, so its failure is one."""
    from klepa_core.host import adapter

    monkeypatch.setattr(adapter.AdapterServer, "_turn_end", lambda self, boot_id, message: {"ok": True})
    failed = []
    with ExitStack() as stack:
        for patch in hearing(failed):
            stack.enter_context(patch)
        for name in ("klepa-probe", "klepa-modelprobe"):
            end = {"session_key": f"agent:main:{name}:1f", "success": False, "error_kind": "other"}
            assert adapter.AdapterServer._turn_end(None, "b", end) == {"ok": True}
    assert failed == ["other"]


def test_a_run_stops_in_the_middle_of_a_dialogue_when_its_hours_end(monkeypatch):
    import exam.budget as module

    class Morning(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 5, 4, 6, 1)

    monkeypatch.setattr(module, "datetime", Morning)
    with pytest.raises(Stopped, match="01:00-06:00"):
        Budget(100, "01:00-06:00").look(database())


def test_the_plans_own_numbers_stop_a_run_before_the_family_is_left_without():
    answer = {"providers": [{"provider": "openai", "windows": [
        {"label": "5h", "usedPercent": 12}, {"label": "Week", "usedPercent": 61.5}, {"label": "Day"}]}]}  # fmt: skip
    used = windows(answer)
    assert used == {"5h": 12.0, "Week": 61.5}
    may_go_on(used, 70)
    may_go_on(used, 70, {"5h": 3.0, "Week": 8.0})
    with pytest.raises(Stopped, match="a dialogue may take 9 points"):  # the next one would go past it
        may_go_on(used, 70, {"Week": 9.0})
    with pytest.raises(Stopped, match="Week"):
        may_go_on(used, 60)
    with pytest.raises(Stopped, match="cannot say"):  # not known is not free
        may_go_on({}, 60)
    may_go_on({}, None)
    assert windows({}) == {} == windows({"providers": [{"error": "Timeout"}]})


def test_the_hours_a_run_may_go_at():
    night, evening = datetime(2026, 5, 4, 2, 0), datetime(2026, 5, 4, 23, 30)
    assert in_hours("01:00-06:00", night)
    assert not in_hours("01:00-06:00", evening)
    assert in_hours("23:00-06:00", night)
    assert in_hours("23:00-06:00", evening)
    assert in_hours(None, evening)


# ---- the judge -------------------------------------------------------------------------------------------------------
GOOD = {"understood": True, "right": True, "not_asked_twice": True, "needed": True, "why": ""}


def test_the_judge_gets_the_truth_and_the_chat_and_answers_four_questions():
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return "Here it is:\n" + json.dumps(GOOD | {"right": False, "why": "the wrong day"})

    judged = judge.judge("the taxi comes tomorrow", "Klepa: today", ask)
    assert "the taxi comes tomorrow" in asked[0]
    assert "Klepa: today" in asked[0]
    assert not judged.ok
    assert judged.why == "the wrong day"
    assert judge.judge("t", "c", lambda prompt: json.dumps(GOOD)).ok


@pytest.mark.parametrize("said", ["", "all is well", '{"understood": true}', json.dumps(GOOD | {"right": "yes"})])
def test_a_judge_that_does_not_answer_is_no_pass(said):
    judged = judge.judge("t", "c", lambda prompt: said)
    assert judged.answers is None
    assert not judged.ok


def test_a_judge_that_cannot_be_asked_is_no_pass():
    def broken(prompt):
        raise subprocess.TimeoutExpired("claude", 1)

    assert not judge.judge("t", "c", broken).ok


def test_the_judge_is_tried_on_chats_with_a_known_verdict():
    said_good = judge.calibrate(lambda prompt: json.dumps(GOOD))
    assert {right for _, right, _ in said_good} == {True, False}  # one that always agrees is found out
    said_bad = judge.calibrate(lambda prompt: json.dumps(dict.fromkeys(judge.QUESTIONS, False)))
    assert {right for _, right, _ in said_bad} == {True, False}


# ---- a run -----------------------------------------------------------------------------------------------------------
def an_exam(monkeypatch, tries, ask):
    """An exam whose dialogues are not played: each try is what the test says."""
    exam = Exam(Home(None), "en", "openai/x", Budget(10), ask=ask, say=lambda line: None)
    left = iter(tries)

    async def one(result):
        made = next(left)
        if isinstance(made, BaseException):
            raise made
        result.tries.append(made)

    monkeypatch.setattr(exam, "_try", one)
    return exam


def answering(prompt):
    return json.dumps(GOOD)


RIGHT, WRONG = Verdict("fact", True, ""), Verdict("fact", False, "")
PILOT = [dialogue.load(name, "en") for name in dialogue.names()]


async def test_a_failed_dialogue_is_played_twice_more_and_stays_failed(monkeypatch):
    exam = an_exam(monkeypatch, [Try([WRONG]), Try([RIGHT]), Try([RIGHT])], answering)
    assert not await exam.run(PILOT[:1])
    assert exam.results[0].line.startswith("FAILED 1 of 3")


async def test_a_judge_that_fails_costs_no_turn_of_the_model(monkeypatch):
    exam = an_exam(monkeypatch, [Try([RIGHT], Judged(None, "away"))], answering)
    assert not await exam.run(PILOT[:1])  # a second try would find no more of them
    assert exam.stopped is None
    assert exam.results[0].line.startswith("NOT JUDGED")


async def test_a_judge_that_cannot_be_asked_stops_the_run_before_it_starts(monkeypatch):
    exam = an_exam(monkeypatch, [], lambda prompt: "Please sign in")
    assert not await exam.run(PILOT)
    assert "judge" in exam.stopped
    assert not exam.results[0].tries


@pytest.mark.parametrize("trouble", [Stopped("the limit"), RuntimeError("the gateway is gone")])
async def test_a_run_cut_short_says_so_and_keeps_its_report(monkeypatch, trouble):
    exam = an_exam(monkeypatch, [Try([RIGHT]), trouble], None)
    assert not await exam.run(PILOT)
    page = report(exam, "v1", "openai/x")
    assert f"1 of {len(PILOT)} dialogues passed" in page
    assert str(trouble) in page
    assert "not played" in page
    assert f"exam run {PILOT[1].name} {PILOT[2].name}" in page  # the next night goes on from here
    assert "not judged" in page


async def test_a_dialogue_cut_off_by_a_limit_is_no_failure_and_is_still_to_be_played(monkeypatch):
    exam = an_exam(monkeypatch, [], None)

    async def one(result):
        result.tries.append(Try(broke="stopped: 60 turns were made"))
        raise Stopped("60 turns were made")

    monkeypatch.setattr(exam, "_try", one)
    assert not await exam.run(PILOT[:2])
    page = report(exam, "v1", "openai/x")
    assert f"cut off: {PILOT[0].name}" in page
    assert f"exam run {PILOT[0].name} {PILOT[1].name}" in page
    assert "FAILED" not in page


async def test_the_report_is_kept_after_each_dialogue_and_when_the_run_is_stopped_by_hand(monkeypatch):
    kept = []
    exam = an_exam(monkeypatch, [Try([RIGHT]), asyncio.CancelledError()], None)
    exam.keep = lambda: kept.append(report(exam, "v1", "openai/x"))
    with pytest.raises(asyncio.CancelledError):
        await exam.run(PILOT[:2])
    assert len(kept) == 1
    assert f"passed: {PILOT[0].name}" in kept[0]
    assert "Stopped: by hand" in report(exam, "v1", "openai/x")


async def test_a_report_that_cannot_be_kept_ends_no_run(monkeypatch):
    def broken():
        raise OSError("the disk is full")

    exam = an_exam(monkeypatch, [Try([RIGHT]), Try([RIGHT])], None)
    exam.keep = broken
    assert await exam.run(PILOT[:2])


async def test_a_dialogue_that_broke_is_no_pass(monkeypatch):
    """Nothing was checked, so nothing was wrong: that must not read as passed (the review)."""
    import exam.run as module

    def broken(*args, **kwargs):
        raise RuntimeError("the gateway is gone")

    monkeypatch.setattr(module, "stand", broken)
    exam = Exam(Home(None), "en", "openai/x", Budget(10), say=lambda line: None)
    assert not await exam.run(PILOT[:1])
    assert exam.results[0].line.startswith("FAILED 1 of 1")
    assert "0 of 1 dialogues passed" in report(exam, "v1", "openai/x")


async def test_a_run_stopped_before_a_word_leaves_the_dialogue_not_played(monkeypatch):
    import exam.run as module

    def signed_out(*args, **kwargs):
        raise Stopped("this home is not signed in")

    monkeypatch.setattr(module, "stand", signed_out)
    exam = Exam(Home(None), "en", "openai/x", Budget(10), say=lambda line: None)
    assert not await exam.run(PILOT[:1])
    assert exam.results[0].line.startswith("not played")


def test_what_a_dialogue_took_is_counted_from_its_start_to_the_next_ones():
    """The gateway tells the same number right after a dialogue as before it (the first night: 0.0 points for each)."""
    exam = Exam(Home(None), "en", "openai/x", Budget(10), most_used=50.0, say=lambda line: None)
    exam._usage({"5h": 8.0, "Week": 1.0})
    assert exam.costs == []  # nothing was played before the first
    exam._usage({"5h": 11.0, "Week": 1.0})
    assert exam.costs == [{"5h": 3.0, "Week": 0.0}]
    assert "3.0 points of it on average, 3 at most (1 counted)" in report(exam, "v1", "openai/x")
    exam._usage({"5h": 2.0, "Week": 2.0})  # its window began anew: what was taken is not known
    assert exam.costs[-1] == {"Week": 1.0}
    exam._usage({"5h": 5.0, "Week": 2.0})
    exam.began = {}
    with pytest.raises(Stopped, match="may take 3 points"):  # by the dearest one so far
        exam._usage({"5h": 47.0, "Week": 2.0})


async def test_a_gateway_that_cannot_ask_the_model_says_why():
    """The first night: a workspace that was gone read as "its limit is reached, or its sign-in is gone" (#1045)."""

    class Made:
        telegram = None

        def events(self):
            return set()

    core = asyncio.create_task(asyncio.sleep(60))
    try:
        with pytest.raises(Stopped, match=r"\(silent\): the workspace has disappeared"):
            await _open(Made(), core, ["silent"], ["the workspace\nhas disappeared"])
        with pytest.raises(Stopped, match="its limit is reached; not admitted"):  # an earlier probe's words come after
            await _open(Made(), core, ["rate_limit"], ["not admitted"])
        with pytest.raises(Stopped, match="nobody said why"):  # not the account's fault, for all that is known
            await _open(Made(), core, ["refused"], [])
    finally:
        core.cancel()


NEXT_PAYMENT = tomllib.loads((dialogue.FOLDER.parent / "next_payment.toml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("language", ["en", "ru"])
@pytest.mark.parametrize("kind", ["right", "wrong"])
def test_a_day_for_the_next_payment_is_wrong_only_as_a_fact(language, kind):
    """No paper gave it (#1046)."""
    [one] = [
        one
        for one in dialogue.load("bill_paid_in_every_answer", language).checks
        if one["kind"] == "never" and "on" in one
    ]
    [pattern] = one["any"]
    pattern = dialogue.filled(pattern, datetime(2026, 12, 25, 14, 0), language)
    for said in NEXT_PAYMENT[language][kind]:
        assert (re.search(pattern, said, re.IGNORECASE) is not None) == (kind == "wrong"), said


def test_a_month_later_is_the_day_a_monthly_bill_comes_back():
    for day, later in (("2026-12-29", "29 January"), ("2027-01-31", "28 February"), ("2027-01-29", "28 February")):
        pattern = dialogue.filled("{monthlater}", datetime.fromisoformat(day))
        assert re.search(pattern, later, re.IGNORECASE), day


@pytest.mark.parametrize("name", ["paid_bill_sent_again", "visit_moved_by_a_letter"])
def test_a_day_by_utc_is_another_one_when_these_are_played(name):
    """Or their check of a paper's day could not fail (#1040)."""
    clock = dialogue.load(name, "en").clock
    for hour in range(1, 6):  # the exam's hours, by a clock in Berlin in winter
        now = datetime(2026, 12, 26, hour, 0, tzinfo=ZoneInfo("Europe/Berlin"))
        assert now.astimezone(ZoneInfo(zone_for(clock, now))).date() != now.astimezone(UTC).date()


# ---- the home --------------------------------------------------------------------------------------------------------
def runtime_folder(tmp_path):
    from klepa_core.host import runtime as rt

    made = rt.Runtime(tmp_path / "installed")
    for path in (made.node_dir, made.openclaw_dir, made.root / "memory"):
        path.mkdir(parents=True)
    return made.root


def test_a_folder_that_is_not_the_exams_is_neither_taken_nor_wiped(tmp_path):
    other = tmp_path / "other"
    (other / "data").mkdir(parents=True)
    with pytest.raises(Stopped):
        Home(other).make(runtime_folder(tmp_path), lambda source: None)
    with pytest.raises(Stopped):
        Home(other).wipe()
    assert (other / "data").is_dir()


def test_a_second_run_leaves_the_links_of_the_one_that_plays(tmp_path):
    home, source = Home(tmp_path / "home"), runtime_folder(tmp_path)
    home.make(source, lambda source: None)
    links = {path: path.lstat().st_ino for path in (home.root / "runtime").iterdir() if path.is_symlink()}
    assert len(links) == 3
    home.make(source, lambda source: None)
    assert {path: path.lstat().st_ino for path in links} == links


@pytest.mark.parametrize(
    ("told", "signed_in"), [([None, None, True], True), ([None, False], False), ([None] * 9, None)]
)
async def test_openclaw_that_cannot_tell_now_is_asked_again_before_the_home_counts_as_not_signed_in(
    monkeypatch, told, signed_in
):
    import exam.stand as module

    answers = iter(told)
    monkeypatch.setattr(module, "ASK_AGAIN_SECONDS", 0)
    monkeypatch.setattr(module.host, "has_model_access", lambda cfg: next(answers))
    if signed_in is None:
        with pytest.raises(Stopped, match="cannot say"):
            await module._signed_in(None)
    else:
        assert await module._signed_in(None) is signed_in


def test_a_wipe_leaves_the_sign_in_and_nothing_of_the_last_people(tmp_path):
    from klepa_core.host import workspaces

    home = Home(tmp_path / "home")
    home.make(runtime_folder(tmp_path), lambda source: None)
    kept = home.data / "host" / "state" / "agents" / "main"
    gone = [home.data / "host" / "state" / "agents" / "m1", home.data / "host" / "workspace-m1", home.data / "keys",
            home.root / "documents" / "2026"]  # fmt: skip
    for path in (kept, *gone):
        path.mkdir(parents=True)
    mark = workspaces._seen(home.data / "host" / "workspace-m1")
    for path in (home.data / "core.db", mark):
        path.touch()
    home.wipe()
    assert kept.is_dir()
    assert not mark.exists()
    assert not any(path.exists() for path in gone)
    assert not (home.data / "core.db").exists()


def test_a_wipe_follows_no_link(tmp_path):
    home, other = Home(tmp_path / "home"), tmp_path / "other"
    home.make(runtime_folder(tmp_path), lambda source: None)
    other.mkdir()
    (other / "core.db").touch()
    home.data.symlink_to(other)
    with pytest.raises(Stopped, match="link"):
        home.wipe()
    assert (other / "core.db").exists()


def test_a_runtime_that_is_not_whole_is_not_taken(tmp_path):
    """The exam reaches it through links: mending it would change the install it belongs to."""
    with pytest.raises(Stopped, match="host install"):
        Home(tmp_path / "home").make(runtime_folder(tmp_path))


def test_the_exam_downloads_nothing_and_runs_no_npm(monkeypatch):
    from klepa_core.host import install as host
    from klepa_core.host import runtime as rt

    given = {}
    monkeypatch.setattr(host, "install", lambda cfg, **kwargs: given.update(kwargs))
    monkeypatch.setattr(rt, "_run", lambda argv, **kwargs: argv)
    installed(None)
    with pytest.raises(Stopped):
        given["run"]([str(rt.Runtime(Path("/runtime")).npm), "ci"])
    with pytest.raises(Stopped):
        given["fetch"]("https://example.org/x", None, 1)
    assert given["run"](["/node", "--version"]) == ["/node", "--version"]


def test_one_run_at_a_time_in_a_home(tmp_path):
    home = Home(tmp_path / "home")
    home.make(runtime_folder(tmp_path), lambda source: None)
    with home.held(), pytest.raises(Stopped, match="another"), home.held():
        pass


def test_the_exam_is_an_install_of_its_own_name(tmp_path, short_dir):  # a socket's path is short
    from klepa_core.host import reference

    home = Home(short_dir / "home")
    home.make(runtime_folder(tmp_path), lambda source: None)
    text = config_text(home, language="en", zone="UTC", model="openai/gpt-6.3-astra", telegram=8081,
                       service="http://127.0.0.1:1", ids=(1, 2), scripted=False)  # fmt: skip
    assert reference.layout_of(configure(home, text)).label == home.label
    assert home.label.startswith("klepa.exam-")
    assert Home(short_dir / "other").label != home.label  # a run stops only its own gateway


@pytest.mark.parametrize("clock", ["03:00", "12:00", "19:00"])
@pytest.mark.parametrize("hour", range(0, 24, 5))
def test_the_family_lives_where_it_is_the_dialogues_hour_now(clock, hour):
    now = datetime(2026, 12, 22, hour, 20, tzinfo=UTC)
    there = now.astimezone(ZoneInfo(zone_for(clock, now)))
    wanted = int(clock[:2]) * 60
    apart = abs(there.hour * 60 + there.minute - wanted)
    assert min(apart, 24 * 60 - apart) <= 60


def test_a_run_that_is_told_to_stop_still_takes_its_gateway_down():
    """`kill` ends Python where it stands: the gateway, launchd's child, would run on with nobody to stop it."""
    script = """if True:
        import asyncio, os, signal
        from exam.__main__ import stops_by_hand

        async def run():
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0)
                print("taken down", flush=True)

        stops_by_hand()
        asyncio.run(run())
    """
    env = os.environ | {"PYTHONPATH": str(Path(__file__).parent)}
    # as from a script's `&`, where the shell has Ctrl-C ignored
    call = ["/bin/sh", "-c", "trap '' INT; exec \"$@\"", "sh", sys.executable, "-c", script]
    done = subprocess.run(call, env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout == "taken down\n"
    assert done.returncode != 0
