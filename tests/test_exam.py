"""The exam's own parts (#730), without a gateway: the dialogues as written, their checks, the limits and the judge."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from exam import dialogue, judge, papers
from exam.budget import Budget, Stopped, in_hours, may_go_on, windows
from exam.checks import Played, after, check
from exam.stand import DRY, Home, config_text, configure, zone_for
from exam.telegram import Shown

NOW = datetime(2026, 5, 4, 18, 30, tzinfo=ZoneInfo("Europe/Berlin"))


def shown(at, text="hello", *, thread=None, gone=False):
    return Shown(at, 1, thread, "text", text, gone=gone)


def played(*messages, sent=(100.0, 200.0), tab=777):
    return Played(sent, NOW, messages, tab)


def database():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE host_run (run_id TEXT, host_message_id INTEGER);"
        "CREATE TABLE host_message (id INTEGER, kind TEXT);"
        "CREATE TABLE event_log (kind TEXT, data TEXT);"
        "CREATE TABLE evidence (channel TEXT);"
        "CREATE TABLE reminder_firing (state TEXT);"
        "CREATE TABLE item (on_date TEXT, at_time TEXT, state TEXT);"
    )
    return conn


# ---- the dialogues ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("language", ["en", "ru"])
@pytest.mark.parametrize("name", dialogue.names())
def test_every_dialogue_can_be_played_in_both_languages(name, language):
    one = dialogue.load(name, language)
    assert one.steps
    assert one.checks
    assert one.truth
    for paper in one.papers.values():
        lines = [dialogue.filled(line, NOW) for line in paper["lines"]]
        assert "{" not in " ".join(lines)
        assert papers.photo(lines)[:2] == b"\xff\xd8" if paper.get("photo") else papers.pdf(lines)[:5] == b"%PDF-"


def test_placeholders_count_from_the_moment_the_words_are_sent():
    assert dialogue.filled("at {time+5} on {date+1}, {iso}", NOW) == "at 18:35 on 05.05.2026, 2026-05-04"


@pytest.mark.parametrize(
    "text",
    [
        '[[step]]\nplace = "tab"\ntext = "hello"\n[[check]]\nkind = "fired"\ncount = 0',  # the chat has no tab
        '[[step]]\nwho = "third"\ntext = "hello"\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\npapers = ["bill"]\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\ntext = { ru = "x" }\n[[check]]\nkind = "fired"\ncount = 0',  # no English words
        '[[step]]\ntext = "hello"\nwhen = 3\n[[check]]\nkind = "fired"\ncount = 0',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "guess"',
        '[[step]]\ntext = "hello"\n[[check]]\nkind = "messages"\nafter = 2',
        '[[step]]\ntext = "hello"',
    ],
)
def test_a_dialogue_that_cannot_be_played_as_written_is_refused(tmp_path, text):
    (tmp_path / "bad.toml").write_text(f'issue = 1\ntitle = "t"\ntruth = "t"\n{text}\n', encoding="utf-8")
    with pytest.raises(dialogue.DialogueError):
        dialogue.load("bad", "en", tmp_path)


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


def test_what_was_stored():
    conn = database()
    conn.execute("INSERT INTO evidence VALUES ('telegram')")
    conn.execute("INSERT INTO reminder_firing VALUES ('sent'), ('missed')")
    conn.execute("INSERT INTO item VALUES ('2026-05-05', '03:00', 'open'), ('2026-05-04', '03:00', 'open')")
    chat = played()
    assert check({"kind": "files", "count": 1}, chat, conn).ok
    assert check({"kind": "fired", "count": 1}, chat, conn).ok
    assert check({"kind": "item", "day": 1, "time": "03:00", "count": 1}, chat, conn).ok
    assert not check({"kind": "item", "day": 2, "time": "03:00", "count": 1}, chat, conn).ok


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


@pytest.mark.parametrize("kind", ["rate_limit", "billing"])
def test_a_run_stops_when_the_account_is_at_its_limit(kind):
    conn = database()
    conn.execute("INSERT INTO event_log VALUES ('turn_failed', ?)", (json.dumps({"reason": kind}),))
    with pytest.raises(Stopped, match="limit is reached"):
        Budget(100).look(conn)


def test_a_run_stops_when_the_background_was_paused_for_the_limit():
    conn = database()
    conn.execute("INSERT INTO event_log VALUES ('background_paused', '{}')")
    with pytest.raises(Stopped, match="limit is reached"):
        Budget(100).look(conn)


def test_the_plans_own_numbers_stop_a_run_before_the_family_is_left_without():
    answer = {"providers": [{"provider": "openai", "windows": [
        {"label": "5h", "usedPercent": 12}, {"label": "Week", "usedPercent": 61.5}, {"label": "Day"}]}]}  # fmt: skip
    used = windows(answer)
    assert used == {"5h": 12.0, "Week": 61.5}
    may_go_on(used, 70)
    with pytest.raises(Stopped, match="Week"):
        may_go_on(used, 60)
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
        Home(other).make(runtime_folder(tmp_path))
    with pytest.raises(Stopped):
        Home(other).wipe()
    assert (other / "data").is_dir()


def test_a_wipe_leaves_the_sign_in_and_nothing_of_the_last_people(tmp_path):
    home = Home(tmp_path / "home")
    home.make(runtime_folder(tmp_path))
    kept = home.data / "host" / "state" / "agents" / "main"
    gone = [home.data / "host" / "state" / "agents" / "m1", home.data / "host" / "workspace-m1", home.data / "keys",
            home.root / "documents" / "2026"]  # fmt: skip
    for path in (kept, *gone):
        path.mkdir(parents=True)
    (home.data / "core.db").touch()
    home.wipe()
    assert kept.is_dir()
    assert not any(path.exists() for path in gone)
    assert not (home.data / "core.db").exists()


def test_one_run_at_a_time_in_a_home(tmp_path):
    home = Home(tmp_path / "home")
    home.make(runtime_folder(tmp_path))
    with home.held(), pytest.raises(Stopped, match="another"), home.held():
        pass


def test_the_exam_is_an_install_of_its_own_name(tmp_path, short_dir):  # a socket's path is short
    from klepa_core.host import reference

    home = Home(short_dir / "home")
    home.make(runtime_folder(tmp_path))
    text = config_text(home, language="en", zone="UTC", model="openai/gpt-5.6-sol", telegram=8081,
                       service="http://127.0.0.1:1", ids=(1, 2), scripted=False)  # fmt: skip
    assert reference.layout_of(configure(home, text)).label == home.label == "klepa.exam.gateway"
    assert Home(home.root, DRY).label != home.label  # a dry run stops only its own


@pytest.mark.parametrize("clock", ["03:00", "12:00", "19:00"])
@pytest.mark.parametrize("hour", range(0, 24, 5))
def test_the_family_lives_where_it_is_the_dialogues_hour_now(clock, hour):
    now = datetime(2026, 12, 22, hour, 20, tzinfo=UTC)
    there = now.astimezone(ZoneInfo(zone_for(clock, now)))
    wanted = int(clock[:2]) * 60
    apart = abs(there.hour * 60 + there.minute - wanted)
    assert min(apart, 24 * 60 - apart) <= 60
