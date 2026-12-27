"""A member's day as a note of their own sentences (#1031): which days, what is offered, the run and the file."""

import asyncio
import json
import stat
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from helpers import MEMBER, OWNER, reader_of, record
from klepa_core.daynotes import DayNotes
from klepa_core.events import EventLog
from klepa_core.forgetting import Forgetting
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.instruction import day_instruction
from klepa_core.host.messages import OwnMessages
from klepa_core.host.tools import ToolRefused
from klepa_core.knowledge import Knowledge, Refused
from klepa_core.modules.budget import tokens
from test_reader import box, worker  # noqa: F401  (fixtures)
from test_tools import issue, signed

ZONE = ZoneInfo("Europe/Berlin")
DAY = "2026-12-25"
CHATS = {"owner": OWNER, "member": MEMBER}


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZONE).timestamp()


class Days:
    """A worker of the reader, the days beside it, and people who say things."""

    def __init__(self, worker, core_db, tmp_path):  # noqa: F811
        self.reader, self.conn, self.clock, self.queue = worker[0], worker[1], worker[2], worker[6]
        self.journal, self.host = core_db[2], tmp_path / "host"
        self.number = 100
        for k, person in ((1, "owner"), (2, "member")):
            self.conn.execute(
                "INSERT OR IGNORE INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k)
            )
            (self.host / f"workspace-m{k}").mkdir(parents=True)
        self.now = [at("2026-12-01 12:00")]
        clock = lambda: self.now[0]  # noqa: E731
        self.reader.clock = self.queue.clock = clock
        self.forgetting = Forgetting(self.conn, self.host, list(CHATS), clock=clock)
        self.notes = DayNotes(
            self.conn, OwnMessages(self.conn, self.journal), self.host, ZONE, CHATS, ["owner"], self.forgetting,
            EventLog(self.conn), clock=clock,
        )  # fmt: skip
        self.reader.days, self.queue.day_text = self.notes, self.notes.prompt
        self.notes.begin()

    def say(self, when, text, person="owner", *, forwarded=False, joined=None, **more):
        self.number += 1
        chat, date_ = CHATS[person], int(at(when))
        message = {"message_id": self.number, "chat": {"id": chat}, "text": text, "from": {"first_name": "X"}} | more
        self.journal.append_batch([{"update_id": self.number, "message": message}], "t")
        self.queue.enqueue(self.number, chat, self.number, chat, date_, forwarded=forwarded)
        row = self.conn.execute("SELECT id FROM host_message WHERE message_id = ?", (self.number,)).fetchone()[0]
        self.conn.execute("UPDATE host_message SET answered_at = 1, joined_to = ? WHERE id = ?", (joined, row))
        return row

    def effect(self, row, tool):
        self.conn.execute("INSERT INTO host_tool_effect VALUES (?, ?, 'x', '{}', 'r', 0)", (row, tool))

    def run(self, when):
        self.now[0] = at(when)
        asyncio.run(self.notes.on_day(when[:10]))

    def rows(self):
        found = self.conn.execute("SELECT person_id, day, phase, state FROM day_note ORDER BY id")
        return [tuple(row) for row in found]

    def one(self):
        return self.conn.execute("SELECT * FROM day_note ORDER BY id DESC LIMIT 1").fetchone()

    def texts(self, day=DAY):
        return [one.text for one in self.notes.messages("owner", date.fromisoformat(day)) if not one.outside]

    def step(self, times=2):
        for _ in range(times):  # a peer's reset, then the unit
            asyncio.run(self.reader.step())

    def play(self, *answers, ok=True, kind=None):
        """The night, each turn naming its numbers; None: it says nothing."""
        for numbers in answers:
            self.step()
            assert self.reader.current is not None
            assert self.reader.current.kind == "day"
            if numbers is not None:
                self.notes.name(self.reader.current.reading_id, numbers)
            self.reader.on_reply(self.reader.current.message_id, ok=ok, kind=kind)
            asyncio.run(self.reader.step())

    def file(self, agent="m1", day=DAY):
        path = self.host / f"workspace-{agent}" / "memory" / f"{day}-day.md"
        return path.read_text() if path.exists() else None


@pytest.fixture
def day(worker, core_db, tmp_path):  # noqa: F811
    return Days(worker, core_db, tmp_path)


@pytest.fixture
def three(day):
    day.say("2026-12-25 14:10", "We take the green tiles.")
    day.say("2026-12-25 14:11", "what is 17 times 23 please")
    day.say("2026-12-25 14:12", "I'm waiting for the plumber's offer.")
    day.run("2026-12-26 04:10")
    return day


# ---- which days ------------------------------------------------------------------------------------------------------
def test_a_day_with_a_talk_is_queued_once(day):
    day.say("2026-12-25 14:10", "We take the green tiles.")
    day.run("2026-12-26 04:10")
    day.run("2026-12-26 04:11")
    assert day.rows() == [("owner", DAY, "pick", "queued")]


def test_none_without_a_talk_and_none_for_who_is_not_named(day):
    day.say("2026-12-25 14:10", "We take the green tiles.", "member")
    day.run("2026-12-26 04:10")
    assert day.rows() == []


def test_a_day_is_from_four_to_four(day):
    day.say("2026-12-25 03:59", "before")
    day.say("2026-12-25 04:00", "the first")
    day.say("2026-12-26 03:59", "the last")
    day.say("2026-12-26 04:00", "after")
    assert day.texts() == ["the first", "the last"]


@pytest.mark.parametrize("night", ["2026-10-25", "2026-03-29"])
def test_in_a_night_with_a_clock_change_each_message_is_in_one_day(day, night):
    eve = (date.fromisoformat(night) - timedelta(days=1)).isoformat()
    day.say(f"{night} 01:30", "in the night")
    day.say(f"{night} 03:30", "before four")
    day.say(f"{night} 04:00", "at four")
    assert (day.texts(eve), day.texts(night)) == (["in the night", "before four"], ["at four"])


def test_at_most_the_last_three_days_with_a_talk(day):
    for number in (20, 21, 22, 24, 25):
        day.say(f"2026-12-{number} 14:00", "We take the green tiles.")
    day.run("2026-12-26 09:00")
    assert [row[1][-2:] for row in day.rows()] == ["22", "24", "25"]


def test_no_day_older_than_core_knows_what_it_made_of_it(day):
    day.say("2026-12-19 14:00", "We take the green tiles.")
    day.run("2026-12-26 04:10")
    assert day.rows() == []


def test_no_day_that_began_before_it_was_turned_on_or_before_a_restore(day):
    day.say("2026-12-25 14:10", "We take the green tiles.")
    day.now[0] = at("2026-12-25 15:00")
    day.conn.execute("DELETE FROM host_setting WHERE key LIKE 'day_notes_from:%'")  # as restore.py does
    day.notes.begin()
    day.run("2026-12-26 04:10")
    assert day.rows() == []
    day.say("2026-12-26 14:10", "We take the green tiles.")
    day.run("2026-12-27 04:10")
    assert [row[1] for row in day.rows()] == ["2026-12-26"]


def test_somebody_put_back_into_the_config_begins_anew(day):
    day.notes.people = []
    day.notes.begin()
    day.notes.people = ["owner"]
    day.now[0] = at("2026-12-25 15:00")
    day.notes.begin()
    day.say("2026-12-25 14:10", "We take the green tiles.")
    day.run("2026-12-26 04:10")
    assert day.rows() == []


# ---- what is offered -------------------------------------------------------------------------------------------------
def test_what_is_not_surely_theirs_is_not_read(day):
    day.say("2026-12-25 14:00", "a forward", forwarded=True)
    day.say("2026-12-25 14:01", "an inline bot's", via_bot={"id": 5})
    record(day.conn, "p1", chat_id=OWNER, message_id=50, kind="photo", caption="a caption of theirs")
    day.queue.enqueue_attachment(OWNER, [(50, 50, "p1")])
    day.conn.execute("UPDATE host_message SET date = ? WHERE message_id = 50", (int(at("2026-12-25 14:02")),))
    row = day.say("2026-12-25 14:03", "taken back")
    day.conn.execute("UPDATE host_message SET cancelled_at = 1 WHERE id = ?", (row,))
    day.say("2026-12-25 14:04", "of the other one", "member")
    assert day.texts() == []


@pytest.mark.parametrize("tool", ["plan", "matter", "remember", "learn_habit", "drop", "done"])
def test_what_core_made_something_of_is_held(day, tool):
    day.effect(day.say("2026-12-25 14:10", "Remind me of the plumber."), tool)
    assert [one.held for one in day.notes.messages("owner", date(2026, 12, 25))] == [True]


def test_what_was_only_looked_up_is_not_held(day):
    row = day.say("2026-12-25 14:10", "We take the green tiles.")
    day.effect(row, "send_original")
    assert [one.held for one in day.notes.messages("owner", date(2026, 12, 25))] == [False]


def test_a_burst_with_a_wish_goes_whole(day):
    first = day.say("2026-12-25 14:10", "The door code is on the fridge.")
    day.say("2026-12-25 14:10", "no, forget that", joined=first)
    day.effect(first, "forget")
    found = day.notes.messages("owner", date(2026, 12, 25))
    assert [(one.text, one.wish) for one in found] == [
        ("The door code is on the fridge.", True), ("no, forget that", True)
    ]  # fmt: skip


# ---- the run and the file --------------------------------------------------------------------------------------------
def test_the_named_sentences_are_the_file(three):
    three.step()
    assert three.reader.current.peer == reader_of("personal:owner")
    message = three.conn.execute(
        "SELECT * FROM host_message WHERE id = ?", (three.reader.current.message_id,)
    ).fetchone()
    assert "2. 14:11 what is 17 times 23 please" in three.queue._message(message)["text"]
    three.play([1, 3])
    assert three.file() == (
        '# 2026-12-25\n- 14:10 "We take the green tiles."\n- 14:12 "I\'m waiting for the plumber\'s offer."\n'
    )
    assert three.rows() == [("owner", DAY, "pick", "done")]
    assert three.file("m2") is None


def test_only_the_owner_of_the_mac_may_read_the_file(three):
    three.play([1])
    path = three.host / "workspace-m1" / "memory"
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE((path / f"{DAY}-day.md").stat().st_mode) == 0o600


def test_none_named_no_file(three):
    three.play([])
    assert three.file() is None
    assert three.one()["lines"] == 0


def test_nothing_offered_no_turn(day):
    day.say("2026-12-25 14:10", "yes those")
    day.run("2026-12-26 04:10")
    day.step()
    assert day.reader.current is None
    assert (day.one()["state"], json.loads(day.one()["dropped"])) == ("done", {"short": 1})


@pytest.mark.parametrize("numbers", [[4], [0], [-1]])
def test_a_number_not_shown_is_refused(three, numbers):
    three.step()
    with pytest.raises(Refused, match="name at most 4 of the numbers in the list"):
        three.notes.name(three.reader.current.reading_id, numbers)


def test_more_than_four_are_refused_and_the_next_call_counts(day):
    for minute in range(6):
        day.say(f"2026-12-25 14:1{minute}", f"We take the green tile {minute}.")
    day.run("2026-12-26 04:10")
    day.step()
    with pytest.raises(Refused, match="at most 4"):
        day.notes.name(day.reader.current.reading_id, [1, 2, 3, 4, 5])
    day.notes.name(day.reader.current.reading_id, [1])
    day.play([2, 2])
    assert day.file().count("\n- ") == 1
    assert "tile 1." in day.file()


def forget(day, when, words="the tiles"):
    before, day.now[0] = day.now[0], at(when)
    day.forgetting.open(f"words:{words}", "owner", "personal:owner", words=words)
    day.now[0] = before


def test_a_wish_since_the_day_began_has_a_look_first(three):
    forget(three, "2026-12-25 20:00")
    three.play([1, 3])
    assert three.file() is None
    three.step()
    text = three.notes.prompt(three.reader.current.reading_id)
    assert text.splitlines()[:2] == ["Things to forget:", "1. the tiles"]
    assert "2. 14:12 I'm waiting" in text
    assert "17 times" not in text
    assert three.notes.phase(three.reader.current.message_id) == "look"
    three.play([1])
    assert three.file() == "# 2026-12-25\n- 14:12 \"I'm waiting for the plumber's offer.\"\n"


def test_a_wish_from_before_the_day_or_undone_or_of_the_other_one_needs_no_look(three):
    forget(three, "2026-12-25 03:00", "one")
    forget(three, "2026-12-25 20:00", "two")
    three.conn.execute("UPDATE note_forget SET state = 'done' WHERE item = 'words:one'")
    three.forgetting.undo("words:two")
    three.forgetting.open("words:x", "member", "personal:member", words="x")
    three.play([1])
    assert three.file() is not None


def test_a_wish_that_comes_during_the_look_has_one_more(three):
    forget(three, "2026-12-25 20:00")
    three.play([1, 3])
    three.now[0] += 60
    three.step()
    three.now[0] += 1
    three.forgetting.open("words:offer", "owner", "personal:owner", words="the offer")
    three.now[0] += 1
    three.play([1], [1])
    assert (three.file(), three.one()["state"], three.one()["lines"]) == (None, "done", 0)


def test_a_look_that_fails_leaves_no_note(three):
    forget(three, "2026-12-25 20:00")
    three.play([1, 3], None, None, None)
    assert (three.file(), three.one()["state"]) == (None, "failed")


def test_a_sentence_that_may_not_be_offered_any_more_is_not_written(three):
    three.step()
    row = three.conn.execute("SELECT id FROM host_message WHERE message_id = 101").fetchone()[0]
    three.effect(row, "forget")
    three.play([1, 3])
    assert three.file().count("\n- ") == 1
    assert "offer" in three.file()


def test_failed_tries_leave_no_note_and_a_busy_provider_counts_none(three):
    three.play(None, ok=False, kind="rate_limit")
    assert (three.one()["state"], three.one()["attempts"]) == ("queued", 0)
    three.now[0] += 86_400
    three.play(None, None, None)
    assert (three.file(), three.one()["state"]) == (None, "failed")


def test_a_restart_begins_a_run_anew_and_ends_what_was_named(three):
    three.step()
    three.notes.name(three.reader.current.reading_id, [1])
    three.reader.current = None
    three.reader.recover()
    assert (three.one()["state"], three.one()["named"]) == ("queued", None)
    three.play([3])
    (three.host / "workspace-m1" / "memory" / f"{DAY}-day.md").unlink()
    three.conn.execute("UPDATE day_note SET lines = NULL")  # Core died before the file was there
    three.reader.recover()
    assert "offer" in three.file()


def test_the_log_and_the_table_have_no_words(three):
    forget(three, "2026-12-25 20:00")
    three.play([1, 3], [])
    kept = str(
        [tuple(row) for table in ("day_note", "event_log") for row in three.conn.execute(f"SELECT * FROM {table}")]
    )
    assert "day_noted" in kept
    assert "tiles" not in kept
    assert "plumber" not in kept


def test_a_link_in_the_folders_place_is_not_written_through(three, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (three.host / "workspace-m1" / "memory").symlink_to(tmp_path / "elsewhere")
    three.play([1])
    assert (list((tmp_path / "elsewhere").iterdir()), three.one()["state"]) == ([], "failed")


@pytest.mark.parametrize("state", ["waiting", "asked"])
def test_a_wish_asked_for_again_while_the_first_is_open_has_its_look(three, state):
    """The second one leaves the row as it is, with the first one's time."""
    forget(three, "2026-12-24 20:00")
    three.conn.execute("UPDATE note_forget SET state = ?", (state,))
    forget(three, "2026-12-25 20:00")
    three.play([1, 3], [1])
    assert "tiles" not in three.file()
    assert "offer" in three.file()  # and there is one look, not one after another


def wish(day, row, tool, at_, **result):
    result |= {} if tool == "forget:refused" else {"status": "hidden"} | result
    day.conn.execute(
        "INSERT INTO host_tool_effect VALUES (?, ?, ?, ?, 'r', ?)", (row, tool, str(at_), json.dumps(result), at_)
    )


@pytest.mark.parametrize("when", ["2026-12-25 23:30", "2026-12-26 08:50"])
@pytest.mark.parametrize(("taken", "note"), [
    (None, False),  # refused, and that was all
    ((1, "the lamp"), False),  # two wishes: the first taken, the second refused
    ((3, "the lamp"), False),  # or the other way round
    ((3, "what I said about the lamp"), False),  # they have the words of any wish in common
    ((3, "my sister's new flat"), False),  # another thing about the same one
    ((3, "my sister's pregnancy"), True),  # refused, and put right
    ((3, "my sister"), True),  # all there is about her
])  # fmt: skip
def test_a_wish_that_was_refused_leaves_the_day_without_a_note(day, taken, note, when):
    day.say("2026-12-25 11:00", "My sister is expecting a baby.")
    row = day.say(when, "forget that about my sister please")
    wish(day, row, "forget:refused", 2, words="what I said about the pregnancy of the sister")
    if taken is not None:
        day.now[0] = at(when)
        day.forgetting.open("words:9", "owner", "personal:owner", words=taken[1])
        wish(day, row, "forget", taken[0], item="words:9")
    day.run("2026-12-26 09:00")
    day.step()
    assert (day.reader.current is not None) == note
    if not note:
        assert json.loads(day.one()["dropped"]) == {"refused": 1}


def test_words_that_were_refused_are_settled_by_the_fact_they_name(day):
    day.say("2026-12-25 11:00", "We take the green tiles.")
    row = day.say("2026-12-25 11:30", "forget the bike lock")
    day.conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, source_kind, quote, status, derived_under_external, "
        "created_by, created_at) "
        "VALUES ('k1', 1, 'shared', 'the bike lock is red', 'message', 'q', 'hidden', 0, 'o', 1)"
    )
    day.forgetting.open("fact:k1", "owner", "shared")
    wish(day, row, "forget:refused", 2, words="the bike lock thing")
    wish(day, row, "forget", 3, item="fact:k1", status="restored")
    assert day.notes._refused("owner", date(2026, 12, 25))  # an undo settles nothing
    wish(day, row, "forget", 4, item="fact:k1")
    assert not day.notes._refused("owner", date(2026, 12, 25))


def test_a_refused_item_is_settled_by_the_same_one_alone(day):
    day.say("2026-12-25 11:00", "We take the green tiles.")
    row = day.say("2026-12-25 11:30", "forget the lamp and the chair")
    wish(day, row, "forget:refused", 2, item="fact:chair")
    wish(day, row, "forget", 3, item="fact:lamp")
    assert day.notes._refused("owner", date(2026, 12, 25))
    wish(day, day.say("2026-12-25 11:40", "yes, the chair too"), "forget", 4, item="fact:chair")
    assert not day.notes._refused("owner", date(2026, 12, 25))


# ---- the morning -----------------------------------------------------------------------------------------------------
@pytest.fixture
def noted(three):
    three.play([1, 3])
    return three


def test_the_last_day_stands_in_the_prompt_the_same_all_day(noted):
    part = noted.notes.morning("m1")
    assert part.splitlines()[0] == "## What this member said on Friday, 25 December"
    assert part.endswith('- 14:10 "We take the green tiles."\n- 14:12 "I\'m waiting for the plumber\'s offer."')
    assert "write them nowhere the family reads" in part
    noted.now[0] = at("2026-12-27 03:59")
    assert noted.notes.morning("m1") == part
    assert tokens(part) <= 800
    assert noted.notes.morning("m2") == ""


def test_a_day_without_a_note_shows_the_one_before_it_and_an_older_one_shows_nothing(noted):
    noted.now[0] = at("2026-12-27 12:00")
    assert "25 December" in noted.notes.morning("m1")
    noted.now[0] = at("2026-12-28 04:00")
    assert noted.notes.morning("m1") == ""


def test_the_morning_keeps_to_its_budget_on_a_whole_line(noted):
    path = noted.host / "workspace-m1" / "memory" / f"{DAY}-day.md"
    path.write_text(f"# {DAY}\n" + "".join(f'- 14:{n:02} "{"tile " * 60}"\n' for n in range(9)))
    lines = [line for line in noted.notes.morning("m1").splitlines() if line.startswith("- ")]
    assert len(lines) == 3
    assert all(line.endswith('"') for line in lines)


@pytest.mark.parametrize(("state", "shown"), [
    ("waiting", False), ("cleaned", False), ("reset", False), ("asked", False), ("failed", False),
    ("done", True), ("undone", True),
])  # fmt: skip
def test_while_something_is_to_be_forgotten_nothing_of_it_is_shown(noted, state, shown):
    forget(noted, "2026-12-26 10:00")
    noted.conn.execute("UPDATE note_forget SET state = ?", (state,))
    assert bool(noted.notes.morning("m1")) == shown


def test_a_wish_from_before_that_day_keeps_nothing_off(noted):
    forget(noted, "2026-12-24 10:00")
    assert noted.notes.morning("m1") == ""  # while it is open: a second wish would leave the row as it is
    noted.conn.execute("UPDATE note_forget SET state = 'cleaned'")
    assert noted.notes.morning("m1")


def test_a_refused_wish_of_the_morning_takes_the_lines_away(noted):
    row = noted.say("2026-12-26 08:00", "forget that from yesterday")
    wish(noted, row, "forget:refused", 2, words="that from yesterday")
    assert noted.notes.morning("m1") == ""


# ---- "no notes of me" ------------------------------------------------------------------------------------------------
def test_a_no_ends_what_waits_and_shows_nothing_and_leaves_the_notes(noted):
    noted.say("2026-12-26 14:10", "The sofa is broken.")
    noted.run("2026-12-27 04:10")
    assert noted.one()["state"] == "queued"
    noted.notes.allow("owner", False)
    assert (noted.one()["state"], noted.notes.morning("m1")) == ("cancelled", "")
    assert noted.file() is not None
    noted.say("2026-12-27 14:10", "The sofa is repaired.")
    noted.notes.begin()  # a restart changes nothing of it
    noted.run("2026-12-28 04:10")
    assert [row[1] for row in noted.rows()] == [DAY, "2026-12-26"]


def test_a_no_while_the_turn_runs_writes_nothing(three):
    three.step()
    three.notes.name(three.reader.current.reading_id, [1])
    three.notes.allow("owner", False)
    three.reader.on_reply(three.reader.current.message_id, ok=True, kind=None)
    three.step()
    assert (three.file(), three.reader.current) == (None, None)


def test_a_yes_with_no_no_before_it_changes_nothing(day):
    day.say("2026-12-25 14:10", "We take the green tiles.")
    day.now[0] = at("2026-12-25 15:00")
    day.notes.allow("owner", True)
    day.run("2026-12-26 04:10")
    assert [row[1] for row in day.rows()] == [DAY]


def test_a_yes_begins_with_the_next_day(day):
    day.now[0] = at("2026-12-25 15:00")
    day.notes.allow("owner", False)
    day.notes.allow("owner", True)
    day.say("2026-12-25 16:00", "We take the green tiles.")
    day.say("2026-12-26 16:00", "The sofa is broken.")
    day.run("2026-12-27 04:10")
    assert [row[1] for row in day.rows()] == ["2026-12-26"]


def test_a_text_that_may_be_a_forward_is_not_theirs(day):
    """Core could not read Telegram's copy, and no turn reached the model, before which the plugin tells of one."""
    row = day.say("2026-12-25 14:10", "We take the green tiles.", **{"from": {}})
    assert day.texts() == []
    day.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, prompt_built_at, host_message_id, reached_model_at) "
        "VALUES ('r', 'b', 1, ?, 1)",
        (row,),
    )
    assert day.texts() == ["We take the green tiles."]


def test_a_secret_on_the_other_side_of_four_keeps_its_neighbour_off(day):
    day.say("2026-12-25 03:58", "what is the wifi password")
    day.say("2026-12-25 04:01", "it is sunflower and blue")
    day.say("2026-12-25 14:00", "We take the green tiles.")
    day.run("2026-12-26 04:10")
    day.step()
    assert "sunflower" not in day.notes.prompt(day.one()["id"])
    assert json.loads(day.one()["dropped"]) == {"near_secret": 1}


def test_a_day_that_waited_too_long_is_given_up(three):
    three.now[0] = at("2027-01-02 09:00")
    three.step()
    assert (three.reader.current, three.one()["state"]) == (None, "cancelled")


def test_a_restart_ends_a_long_pause_and_the_day_of_somebody_who_left(three):
    three.conn.execute("UPDATE day_note SET not_before = ?", (three.now[0] + 86_400,))
    three.reader.recover()
    assert three.one()["not_before"] == three.now[0] + 1800
    three.conn.execute("UPDATE day_note SET state = 'done', named = '[1]', given = '[[1, 0]]'")
    three.notes.members = {}
    three.reader.recover()
    assert (three.one()["state"], three.file()) == ("cancelled", None)


def test_with_nobody_named_nothing_happens(day):
    day.notes.people = []
    day.notes.begin()
    day.say("2026-12-25 14:10", "We take the green tiles.")
    day.run("2026-12-26 04:10")
    day.step(3)
    assert (day.rows(), day.reader.current) == ([], None)
    assert not day.conn.execute("SELECT 1 FROM host_setting WHERE key LIKE 'day_notes%'").fetchall()


# ---- the one-time notice, when it is on ----------
@pytest.fixture
def telling(day):
    """What is sent, and Telegram's word on it."""
    outbox = Outbox(day.conn, None, EventLog(day.conn), bot="family")
    day.notes.notice = lambda person, key: outbox.enqueue_text(key, CHATS[person], "NOTICE")

    def evening(when, state="CONFIRMED"):
        day.now[0] = at(when)
        asyncio.run(day.notes.tell(when[:10]))
        day.conn.execute(
            "UPDATE outbound SET state = ?, updated_at = ? WHERE state = 'PENDING'",
            (state, datetime.fromtimestamp(at(when), ZONE).isoformat()),
        )
        return [tuple(row) for row in day.conn.execute("SELECT chat_id, state FROM outbound ORDER BY id")]

    return evening


def test_who_is_to_be_told_has_no_note_before_and_is_told_once(day, telling):
    day.say("2026-12-24 14:00", "We take the green tiles.")
    day.run("2026-12-25 04:10")
    assert day.rows() == []
    assert telling("2026-12-25 19:00") == [(OWNER, "CONFIRMED")]  # of the two members the one in the config
    day.say("2026-12-25 20:00", "The sofa is broken.")
    day.run("2026-12-26 04:10")
    assert day.rows() == []  # that day had begun before they knew
    day.say("2026-12-26 14:00", "The sofa is repaired.")
    day.run("2026-12-27 04:10")
    assert [row[1] for row in day.rows()] == ["2026-12-26"]
    day.notes.begin()  # a restart
    assert len(telling("2026-12-27 19:00")) == 1


def test_a_notice_on_its_way_is_not_sent_twice_and_one_that_failed_is_sent_again(day, telling):
    assert telling("2026-12-25 19:00", "SENDING") == [(OWNER, "SENDING")]
    assert telling("2026-12-26 19:00") == [(OWNER, "SENDING")]
    day.conn.execute("UPDATE outbound SET state = 'FAILED'")
    day.say("2026-12-26 20:00", "We take the green tiles.")
    day.run("2026-12-27 04:10")
    assert day.rows() == []
    assert telling("2026-12-27 19:00") == [(OWNER, "FAILED"), (OWNER, "CONFIRMED")]


def test_a_notice_nobody_knows_the_end_of_is_sent_again(day, telling):
    assert telling("2026-12-25 19:00", "UNKNOWN") == [(OWNER, "UNKNOWN")]
    assert telling("2026-12-26 19:00") == [(OWNER, "UNKNOWN"), (OWNER, "CONFIRMED")]


def test_the_nights_job_tells_too_when_the_mac_slept_through_the_evening(day, telling):
    day.run("2026-12-26 04:10")
    assert [tuple(row) for row in day.conn.execute("SELECT chat_id, state FROM outbound")] == [(OWNER, "PENDING")]
    day.conn.execute("UPDATE outbound SET state = 'FAILED'")
    assert telling("2026-12-26 19:00") == [(OWNER, "FAILED"), (OWNER, "CONFIRMED")]  # the same day still


def test_what_was_told_before_a_restore_brings_no_day_from_before_it(day, telling):
    """The snapshot was taken before Core noted that they know; the restore began their days anew at noon."""
    telling("2026-12-25 19:00")
    day.now[0] = at("2026-12-26 12:00")
    day.conn.execute("DELETE FROM host_setting WHERE key LIKE 'day_notes_from:%'")
    day.notes.begin()
    day.say("2026-12-26 09:00", "We take the green tiles.")
    day.say("2026-12-27 09:00", "The sofa is broken.")
    day.run("2026-12-28 04:10")
    assert [row[1] for row in day.rows()] == ["2026-12-27"]


def test_a_no_takes_back_a_notice_that_waits_and_a_yes_has_it_sent(day, telling):
    day.now[0] = at("2026-12-25 19:00")
    asyncio.run(day.notes.tell(DAY))
    day.notes.allow("owner", False)
    assert telling("2026-12-26 19:00") == [(OWNER, "FAILED")]
    day.notes.allow("owner", True)
    assert telling("2026-12-27 19:00") == [(OWNER, "FAILED"), (OWNER, "CONFIRMED")]


def test_who_wants_no_notes_is_told_nothing(day, telling):
    day.notes.allow("owner", False)
    assert telling("2026-12-25 19:00") == []


def test_with_the_switch_off_nobody_is_told_and_no_day_waits(day):
    asyncio.run(day.notes.tell("2026-12-25"))
    assert not day.conn.execute("SELECT 1 FROM outbound").fetchall()
    day.say("2026-12-25 14:00", "We take the green tiles.")
    day.run("2026-12-26 04:10")
    assert [row[1] for row in day.rows()] == [DAY]


# ---- what its turn may do --------------------------------------------------------------------------------------------
@pytest.fixture
def dbox(box, core_db, tmp_path):  # noqa: F811
    conn = box.conn
    conn.execute("INSERT OR IGNORE INTO member_mask(person_id, k, assigned_at) VALUES ('owner', 1, 0)")
    box.days = DayNotes(
        conn, OwnMessages(conn, core_db[2]), tmp_path, ZONE, CHATS, ["owner"], Forgetting(conn, tmp_path, list(CHATS)),
        EventLog(conn),
    )  # fmt: skip
    return box


def test_the_turn_may_only_name_sentences_while_it_runs(dbox):
    peer = reader_of("personal:owner")
    issue(dbox.conn, peer, "run-1")
    row = dbox.conn.execute("SELECT host_message_id FROM host_run WHERE run_id = 'run-1'").fetchone()[0]
    dbox.conn.execute(
        "INSERT INTO day_note(person_id, day, state, given, host_message_id, queued_at) "
        "VALUES ('owner', ?, 'running', '[[1, 0], [2, 0]]', ?, 0)",
        (DAY, row),
    )
    call = lambda tool, params, n: dbox.call(tool, signed(tool, params, "run-1", f"call_{n}"))  # noqa: E731
    with pytest.raises(ToolRefused, match="a day's turn may only name sentences"):
        call("recall", {"query": "tiles"}, 1)
    with pytest.raises(ToolRefused, match="name at most 4"):
        call("name_sentences", {"numbers": [3]}, 2)
    assert call("name_sentences", {"numbers": [2]}, 3) == {"status": "noted", "sentences": 1}
    dbox.conn.execute("UPDATE day_note SET state = 'done'")
    with pytest.raises(ToolRefused, match="the day is over"):
        call("name_sentences", {"numbers": [2]}, 4)


@pytest.fixture
def said(dbox, core_db):
    """The owner's own message, and a turn that answers it."""
    core_db[2].append_batch([{"update_id": 900, "message": {
        "message_id": 900, "chat": {"id": OWNER}, "text": "no notes of me please, and forget the baby",
        "from": {"first_name": "X"}}}], "t")  # fmt: skip
    dbox.messages = OwnMessages(dbox.conn, core_db[2])
    dbox.knowledge = Knowledge(dbox.conn, EventLog(dbox.conn), zone=ZONE)
    issue(dbox.conn, OWNER, "run-1")
    dbox.conn.execute("UPDATE host_message SET source_update_id = 900, message_id = 900 WHERE kind = 'text'")
    return lambda tool, params, n: dbox.call(tool, signed(tool, params, "run-1", f"call_{n}"))


def test_the_persons_own_word_turns_the_notes_off_and_on(dbox, said):
    no = {"kind": "notes", "value": "off", "quote": "no notes of me please"}
    assert said("learn_habit", no, 1)["status"] == "learned"
    assert not dbox.days._wanted("owner")
    for wrong in (no | {"value": "never"}, no | {"quote": "keep notes again"}, no | {"quote": " "}):
        with pytest.raises(ToolRefused):
            said("learn_habit", wrong | {"value": wrong["value"].replace("off", "on")}, wrong["quote"] + wrong["value"])
    assert not dbox.days._wanted("owner")
    said("learn_habit", no | {"value": "on"}, 5)
    assert dbox.days._wanted("owner")
    assert not dbox.conn.execute("SELECT 1 FROM habit").fetchall()  # it is no way of answering


def test_a_refused_forget_leaves_its_mark_and_an_undo_none(dbox, said):
    with pytest.raises(ToolRefused):
        said("forget", {"words": "the pregnancy"}, 1)
    for n, params in enumerate(({"item": "words:77", "undo": True}, {}), 2):
        with pytest.raises(ToolRefused):
            said("forget", params, n)
    rows = dbox.conn.execute("SELECT tool, result FROM host_tool_effect").fetchall()
    assert [tuple(row) for row in rows] == [("forget:refused", '{"words": "the pregnancy"}')]


def test_a_persons_turn_may_not_call_it(dbox):
    issue(dbox.conn, OWNER, "run-1")
    with pytest.raises(ToolRefused, match="only a day's turn names sentences"):
        dbox.call("name_sentences", signed("name_sentences", {"numbers": [1]}, "run-1", "call_1"))


def test_the_instruction_of_a_day_stays_small():
    assert max(tokens(day_instruction(phase)) for phase in ("pick", "look")) <= 400
