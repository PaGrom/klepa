"""A forgotten thing leaves the notes of every member it concerns (#627; forgetting.py): which agents, what a look shows
the model, what goes out of a file and comes back with an undo. The model is played by the test: it names lines."""

import json
from datetime import time
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER, Clock
from klepa_core import db
from klepa_core import forgetting as forgetting_module
from klepa_core.config import Member
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.forgetting import (
    ASKED,
    CAP,
    NIGHT_SECONDS,
    PART_CHARS,
    QUESTION_SECONDS,
    SETTLE_SECONDS,
    THINGS,
    Forgetting,
    Question,
    same_line,
)
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.knowledge import Refused

A, B, GONE = Member("p-a", 1, "Ann", "owner"), Member("p-b", 2, "Bob", "member"), Member("p-g", 7, "Gil", "member")


class Stand:
    def __init__(self, conn, host_dir):
        self.conn, self.host_dir, self.clock, self.busy = conn, host_dir, Clock(), set()
        for k, member in ((1, A), (2, B), (7, GONE)):
            conn.execute("INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (member.person_id, k))
        self.start()

    def start(self):
        """A start of Core."""
        self.forgetting = Forgetting(
            self.conn, self.host_dir, [A.person_id, B.person_id], busy=self.busy.__contains__, clock=self.clock
        )
        self.forgetting.recover()

    def path(self, agent, name="MEMORY.md"):
        return self.host_dir / f"workspace-{agent}" / name

    def note(self, agent, text, name="MEMORY.md"):
        path = self.path(agent, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def words(self, text, *, asker=A, space=None, item=None):
        """A forget of something, by its words: the look needs no fact for it."""
        item = item or f"words:{text}"
        with transaction(self.conn):
            self.forgetting.open(item, asker.person_id, space or f"personal:{asker.person_id}", words=text)
        return item

    def undo(self, item):
        with transaction(self.conn):
            return self.forgetting.undo(item)

    def begin(self):
        """The reader issues the next look, as it would."""
        look = self.forgetting.next_look()
        if look is not None:
            self.conn.execute("UPDATE note_look SET state = 'running' WHERE id = ?", (look,))
        return look

    def end(self, look, state="done"):
        self.conn.execute("UPDATE note_look SET state = ? WHERE id = ?", (state, look))
        self.forgetting.ended(look)

    def numbered(self, look, text):
        """[file, line] of each line of the prompt that holds the text."""
        found, file = [], 0
        for line in self.forgetting.prompt(look).splitlines():
            if line.startswith("File "):
                file = int(line.split()[1].rstrip(":"))
            elif file and text in line:
                found.append([file, int(line.split(":", 1)[0].lstrip("*"))])
        return found

    def look(self, *texts):
        """A whole look in which the model names the lines that hold each thing's text, thing by thing."""
        look = self.begin()
        assert look is not None
        while look is not None:
            named = [[*at, n] for n, text in enumerate(texts, start=1) for at in self.numbered(look, text)]
            self.forgetting.name(look, named)
            self.end(look)
            look = self.begin()

    def states(self, item):
        rows = self.conn.execute("SELECT agent, state FROM note_forget WHERE item = ? ORDER BY id", (item,))
        return {row["agent"]: row["state"] for row in rows}


@pytest.fixture
def stand(core_db, tmp_path):
    _, conn, _ = core_db
    return Stand(conn, tmp_path / "host")


# ---- whose notes -----------------------------------------------------------------------------------------------------
def test_a_private_forget_concerns_the_askers_notes_only(stand):
    assert stand.states(stand.words("tea", asker=B)) == {"m2": "waiting"}


def test_a_shared_forget_concerns_every_agent_also_of_one_who_left(stand):
    item = stand.words("tea", space="shared")
    assert stand.states(item) == {"m1": "waiting", "m2": "waiting", "m7": "waiting"}
    away = stand.conn.execute("SELECT agent FROM note_forget WHERE away = 1").fetchall()
    assert [row[0] for row in away] == ["m7"]


def test_forgetting_twice_makes_one_row(stand):
    stand.words("tea")
    item = stand.words("tea")
    assert stand.conn.execute("SELECT COUNT(*) FROM note_forget WHERE item = ?", (item,)).fetchone()[0] == 1


# ---- what a look shows and takes -------------------------------------------------------------------------------------
def test_named_lines_go_and_are_kept_for_an_undo(stand):
    path = stand.note("m1", "- likes tea\n- lives by the river\n")
    daily = stand.note("m1", "tea again\n", "memory/2026-12-01.md")
    item = stand.words("tea")
    stand.look("tea")
    assert path.read_text() == "- lives by the river\n"
    assert stand.states(item) == {"m1": "cleaned"}
    assert stand.undo(item) == 2
    assert path.read_text() == "- lives by the river\n- likes tea\n"
    assert daily.read_text() == "tea again\n"
    assert stand.states(item) == {"m1": "undone"}


def test_the_prompt_holds_the_things_and_the_notes_and_marks_a_likely_line(stand):
    stand.note("m1", "the code is 5\n\n25 plums\n")
    stand.words("5")
    look = stand.begin()
    lines = stand.forgetting.prompt(look).splitlines()
    assert "1. 5" in lines
    assert "*1: the code is 5" in lines
    assert "3: 25 plums" in lines  # not the value as a word of its own; the blank line keeps its number
    assert stand.forgetting.prompt(look).splitlines() == lines


def test_undo_adds_no_line_that_is_there(stand):
    path = stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.look("tea")
    path.write_text("- likes tea\n")  # put back by hand
    assert stand.undo(item) == 0
    assert path.read_text() == "- likes tea\n"


def test_of_two_equal_lines_only_the_named_one_goes_and_the_undo_returns_it(stand):
    path = stand.note("m1", "Bank\n- 1234\nBike lock\n- 1234\n")
    item = stand.words("bike lock code")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 4, 1]])
    stand.end(look)
    assert path.read_text() == "Bank\n- 1234\nBike lock\n"
    assert stand.undo(item) == 1
    assert path.read_text() == "Bank\n- 1234\nBike lock\n- 1234\n"


def test_a_note_that_changed_meanwhile_loses_only_the_named_line(stand):
    path = stand.note("m1", "- likes tea\n- tea at five\n")
    stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1], [1, 2, 1]])
    path.write_text("- likes tea\n- tea at six\n- new and kept\n")
    stand.end(look)
    assert path.read_text() == "- tea at six\n- new and kept\n"  # the rewritten line is another one


def test_an_emptied_note_stays_as_an_empty_file(stand):
    path = stand.note("m1", "- likes tea\n")
    stand.words("tea")
    stand.look("tea")
    assert path.exists()  # a restore puts back a file that is missing
    assert path.read_bytes() == b""


def test_a_cap_holds_back_the_lines_of_a_thing_that_stands_everywhere(stand):
    text = "".join(f"- tea {n}\n" for n in range(CAP + 1))
    path = stand.note("m1", text)
    item = stand.words("tea")
    stand.look("tea")
    assert path.read_text() == text
    assert stand.states(item) == {"m1": "failed"}
    assert stand.conn.execute("SELECT reason FROM note_forget").fetchone()[0] == "many"
    stand.clock.now += 3 * NIGHT_SECONDS
    assert stand.begin() is None  # not tried again


# ---- more lines than go by themselves -------------------------------------------------------------------------------
class Asked:
    """The stand with somebody to ask: what is sent, and the presses."""

    def __init__(self, stand, chats):
        self.stand, self.conn = stand, stand.conn
        self.outbox = Outbox(stand.conn, None, EventLog(stand.conn), bot="family")
        self.told = []
        self.question = Question(
            self.outbox, "asked {when}: {lines}", "all {lines}", chats, (time(22), time(8)), ZoneInfo("Europe/Berlin")
        )
        self.start()

    def start(self):
        self.stand.start()
        self.stand.forgetting.question = self.question
        self.stand.forgetting.unsure = lambda item, asker: self.told.append((item, asker))

    def many(self, agent="m1", n=CAP + 1):
        self.text = "".join(f"- tea {at}\n" for at in range(n))
        return self.stand.note(agent, self.text)

    def sent(self):
        rows = self.conn.execute("SELECT chat_id, payload FROM outbound WHERE method = 'sendMessage' ORDER BY id")
        return [(row["chat_id"], json.loads(row["payload"])["text"]) for row in rows]

    def arrived(self):
        """Telegram took what was sent."""
        self.conn.execute(
            "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id "
            "WHERE state = 'PENDING' AND method = 'sendMessage'"
        )

    def button(self):
        return self.conn.execute("SELECT * FROM button_action ORDER BY rowid DESC LIMIT 1").fetchone()

    def press(self, person=A, button=None):
        return self.stand.forgetting.pressed(button or self.button(), person.person_id)


@pytest.fixture
def asked(stand):
    return Asked(stand, {A.person_id: OWNER, B.person_id: 2})


def test_more_lines_than_the_cap_go_after_a_press_and_come_back_with_an_undo(asked, stand):
    path = asked.many()
    item = stand.words("tea")
    stand.look("tea")
    assert (stand.states(item), path.read_text()) == ({"m1": "asked"}, asked.text)
    [(chat, text)] = asked.sent()
    assert (chat, text.rpartition(": ")[2]) == (OWNER, str(CAP + 1))
    assert "tea" not in text  # else the chat would hold it again
    path.write_text(asked.text + "- tea, noted since\n")
    assert asked.press() is True
    assert (stand.states(item), path.read_text()) == ({"m1": "cleaned"}, "- tea, noted since\n")
    assert asked.press() is False  # once
    assert asked.told == []
    assert stand.undo(item) == CAP + 1


def test_after_a_press_the_talk_begins_anew_once_more(asked, stand):
    """It ran on while the lines were still in the notes."""
    item = stand.words("tea")
    assert stand.begin() is None  # no notes yet
    stand.forgetting.begun_anew("m1", stand.forgetting.owes_reset("m1"), ())
    asked.many()
    stand.look("tea")
    assert stand.states(item) == {"m1": "asked"}
    asked.press()
    assert stand.states(item) == {"m1": "cleaned"}
    assert stand.forgetting.owes_reset("m1")


def test_only_the_asker_presses(asked, stand):
    path = asked.many()
    item = stand.words("tea")
    stand.look("tea")
    assert asked.press(B) is False
    assert stand.forgetting.pressed(asked.button(), None) is False
    assert (stand.states(item), path.read_text()) == ({"m1": "asked"}, asked.text)


def test_without_a_press_for_a_day_nothing_goes(asked, stand):
    path = asked.many()
    item = stand.words("tea")
    stand.look("tea")
    asked.arrived()
    stand.clock.now += QUESTION_SECONDS - 1
    assert (stand.begin(), stand.states(item)) == (None, {"m1": "asked"})
    stand.clock.now += 2
    assert (stand.begin(), stand.states(item)) == (None, {"m1": "failed"})
    assert stand.forgetting.owes_reset("m1")  # the talk at least is clean
    assert (asked.press(), path.read_text()) == (False, asked.text)
    stand.words("dog")
    stand.look("dog")
    assert (asked.told, len(asked.sent())) == ([], 1)  # the question said it already, also when another look ends
    assert stand.conn.execute("SELECT COUNT(*) FROM note_line").fetchone()[0] == 0
    stand.clock.now += 3 * NIGHT_SECONDS
    assert stand.begin() is None
    stand.words("tea")  # asked for once more: another question
    stand.look("tea")
    assert (stand.states(item), len(asked.sent())) == ({"m1": "asked"}, 2)


def test_a_question_at_night_waits_and_its_day_counts_from_the_morning(asked, stand):
    from datetime import datetime

    stand.clock.now = datetime(2027, 1, 15, 2, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    asked.many()
    stand.words("tea")
    stand.look("tea")
    morning = datetime(2027, 1, 15, 8, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()
    assert asked.conn.execute("SELECT next_attempt_at FROM outbound").fetchone()[0] == morning
    assert asked.button()["expires_at"] == morning + QUESTION_SECONDS


def test_nobody_is_asked_about_another_members_notes(asked, stand):
    path = asked.many("m2")
    item = stand.words("tea", space="shared")
    stand.look("tea")
    assert stand.states(item)["m2"] == "failed"
    assert (asked.sent(), asked.told, path.read_text()) == ([], [(item, A.person_id)], asked.text)


def test_an_asker_without_a_chat_is_not_asked_nor_anybody_about_what_was_hidden_long_ago(asked, stand):
    asked.many("m7")
    left = stand.words("tea", asker=GONE)
    stand.look("tea")
    asked.many("m1")
    told = stand.words("tea")
    stand.conn.execute("UPDATE note_forget SET told_at = created_at WHERE item = ?", (told,))  # schema 53
    stand.look("tea")
    assert (stand.states(left)["m7"], stand.states(told)["m1"], asked.sent()) == ("failed", "failed", [])


def test_a_question_that_never_left_is_made_good_by_the_word_that_it_may_come_up(asked, stand):
    asked.many()
    item = stand.words("tea")
    stand.look("tea")
    stand.clock.now += QUESTION_SECONDS + 1  # Telegram was away all day
    assert stand.begin() is None
    assert asked.told == [(item, A.person_id)]


def test_the_asker_does_not_learn_that_another_members_notes_hold_it(asked, stand):
    """With a question about their own notes open, a second word could only mean somebody else's."""
    asked.many("m1"), asked.many("m2")
    item = stand.words("tea", space="shared")
    stand.look("tea")
    assert {agent: state for agent, state in stand.states(item).items() if agent != "m7"} == {
        "m1": "asked",
        "m2": "failed",
    }
    assert (len(asked.sent()), asked.told) == (1, [])
    asked.press()
    assert asked.told == [(item, A.person_id)]  # as after any forget that did not work everywhere


def test_another_members_notes_first_do_not_cost_the_asker_the_question(asked, stand):
    asked.many("m1"), asked.many("m2")
    item = stand.words("tea", asker=B, space="shared")
    stand.look("tea")
    assert (stand.states(item)["m1"], stand.states(item)["m2"], asked.told) == ("failed", "asked", [])


def test_a_look_that_failed_first_does_not_cost_the_question(asked, stand):
    asked.many()
    item = stand.words("tea")
    look = stand.begin()
    stand.clock.now += 60
    stand.end(look, "failed")
    assert (stand.states(item), asked.told) == ({"m1": "failed"}, [(item, A.person_id)])
    stand.clock.now += NIGHT_SECONDS + 1
    stand.look("tea")
    assert stand.states(item) == {"m1": "asked"}


def test_a_press_takes_no_line_whose_equals_changed_since(asked, stand):
    """Which of them was meant is no longer known: the look after the reset sees it again."""
    head = "".join(f"- tea {at}\n" for at in range(CAP))
    path = stand.note("m1", f"Bank\n- 1234\nTea\n- 1234\n{head}")
    item = stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 4, 1], *([1, 5 + at, 1] for at in range(CAP))])
    stand.end(look)
    path.write_text("- 1234\n" + path.read_text())
    asked.press()
    assert path.read_text() == "- 1234\nBank\n- 1234\nTea\n- 1234\n"
    assert stand.states(item) == {"m1": "cleaned"}


def test_a_press_during_a_look_waits_for_its_end(asked, stand):
    """Else its numbers would mean other lines, and its next part would skip some."""
    head = "".join(f"- tea {at}\n" for at in range(CAP))
    text = f"Tea\n- 1234\nBike\n- 1234\n{head}"
    path = stand.note("m1", text)
    tea = stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 2, 1], *([1, 5 + at, 1] for at in range(CAP))])
    stand.end(look)
    bike = stand.words("bike")
    look = stand.begin()
    assert asked.press() is True
    assert (path.read_text(), stand.states(tea)) == (text, {"m1": "asked"})
    assert asked.press() is False
    stand.clock.now += 2 * QUESTION_SECONDS  # a pressed one does not run out
    stand.conn.execute("UPDATE note_look SET state = 'queued', not_before = ? WHERE id = ?", (stand.clock() + 9, look))
    assert stand.begin() is None  # the look backs off
    assert stand.states(tea) == {"m1": "asked"}
    stand.conn.execute("UPDATE note_look SET state = 'running' WHERE id = ?", (look,))
    stand.forgetting.name(look, [[1, 4, 1]])
    stand.end(look)
    assert stand.begin() is None
    assert path.read_text() == "Tea\nBike\n"
    assert (stand.states(tea), stand.states(bike)) == ({"m1": "cleaned"}, {"m1": "cleaned"})


def test_an_undo_takes_the_question_back(asked, stand):
    path = asked.many()
    item = stand.words("tea")
    stand.look("tea")
    assert stand.undo(item) == 0
    assert asked.press() is False
    assert (stand.states(item), path.read_text()) == ({"m1": "undone"}, asked.text)
    assert asked.button()["used_at"] is not None
    row = stand.conn.execute("SELECT state, last_error FROM outbound").fetchone()
    assert tuple(row) == ("FAILED", "withdrawn")  # it had not left yet


def test_a_question_outlives_a_start_of_core(asked, stand):
    path = asked.many()
    item = stand.words("tea")
    stand.look("tea")
    asked.start()
    assert asked.press() is True
    assert (stand.states(item), path.read_text()) == ({"m1": "cleaned"}, "")


def test_what_another_forget_took_meanwhile_moves_no_press_to_another_line(asked, stand):
    """Equal lines are told apart by their number: those that go before the press no longer count."""
    head = "".join(f"- tea {at}\n" for at in range(CAP))
    path = stand.note("m1", f"- 1234\nBike\n- 1234\nBank\n- 1234\n{head}")
    tea, bike = stand.words("tea"), stand.words("bike")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 3, 1], *([1, 6 + at, 1] for at in range(CAP)), [1, 1, 2]])
    stand.end(look)
    assert (stand.states(tea), stand.states(bike)) == ({"m1": "asked"}, {"m1": "cleaned"})
    assert path.read_text() == f"Bike\n- 1234\nBank\n- 1234\n{head}"
    asked.press()
    assert path.read_text() == "Bike\nBank\n- 1234\n"


def test_a_line_another_forget_took_is_out_already_at_the_press(asked, stand):
    head = "".join(f"- tea {at}\n" for at in range(CAP))
    path = stand.note("m1", f"- 1234\nBank\n- 1234\n{head}")
    stand.words("tea"), stand.words("bike")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1], *([1, 4 + at, 1] for at in range(CAP)), [1, 1, 2]])
    stand.end(look)
    asked.press()
    assert path.read_text() == "Bank\n- 1234\n"


def test_a_press_that_cannot_write_is_tried_at_night_and_told(asked, stand, monkeypatch):
    path = asked.many()
    item = stand.words("tea")
    stand.look("tea")

    def full(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr("klepa_core.forgetting.replace_atomically", full)
    assert asked.press() is True
    assert (stand.states(item), asked.told, path.read_text()) == ({"m1": "failed"}, [(item, A.person_id)], asked.text)
    assert stand.conn.execute("SELECT reason FROM note_forget").fetchone()[0] == "tries"


# ---- by words --------------------------------------------------------------------------------------------------------
def by_words(stand, words, asker=A):
    with transaction(stand.conn):
        return stand.forgetting.open_words(words, asker.person_id)


def test_words_are_for_the_askers_notes_and_have_an_id_of_their_own(stand):
    tea, dog = by_words(stand, "tea"), by_words(stand, "the dog", B)
    assert tea != dog
    assert (stand.states(tea), stand.states(dog)) == ({"m1": "waiting"}, {"m2": "waiting"})
    assert by_words(stand, " TEA ") == tea
    assert by_words(stand, "tea", B) not in (tea, dog)
    stand.undo(tea)
    assert by_words(stand, "tea") != tea


def test_words_are_undone_by_their_asker_only(stand):
    path = stand.note("m1", "- likes tea\n")
    item = by_words(stand, "tea")
    stand.look("tea")
    for person, which in ((B, item), (A, "words:99")):
        with pytest.raises(Refused), transaction(stand.conn):
            stand.forgetting.undo_words(which, person.person_id)
    assert path.read_text() == ""
    with transaction(stand.conn):
        stand.forgetting.undo_words(item, A.person_id)
    assert path.read_text() == "- likes tea\n"
    with pytest.raises(Refused), transaction(stand.conn):
        stand.forgetting.undo_words(item, A.person_id)


@pytest.mark.parametrize(
    "line", [[2, 1, 1], [0, 1, 1], [1, 0, 1], [1, 4, 1], [1, 1, 2], [1, 1, 0], [1, 2, 1]],
    ids=["no file", "file 0", "line 0", "past the end", "no thing", "thing 0", "blank"],
)  # fmt: skip
def test_what_was_not_shown_cannot_be_named(stand, line):
    path = stand.note("m1", "- likes tea\n\n- more\n")
    stand.words("tea")
    look = stand.begin()
    with pytest.raises(Refused):
        stand.forgetting.name(look, [[1, 1, 1], line])
    assert stand.conn.execute("SELECT COUNT(*) FROM note_line").fetchone()[0] == 0  # the whole call
    assert path.read_text() == "- likes tea\n\n- more\n"


def test_a_link_in_the_notes_is_never_followed(stand, tmp_path):
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("likes tea\n")
    stand.path("m1", "memory").mkdir(parents=True)
    stand.path("m1", "memory/link.md").symlink_to(elsewhere)
    path = stand.note("m1", "- likes tea\n")
    stand.words("tea")
    look = stand.begin()
    assert len(stand.numbered(look, "tea")) == 1
    stand.forgetting.name(look, [[1, 1, 1]])
    path.unlink()
    path.symlink_to(elsewhere)  # changed into one meanwhile
    stand.end(look)
    assert elsewhere.read_text() == "likes tea\n"


def test_no_notes_need_no_model(stand):
    item = stand.words("tea")
    assert stand.begin() is None
    assert stand.states(item) == {"m1": "cleaned"}


# ---- several parts, several things -----------------------------------------------------------------------------------
def test_long_notes_go_in_parts_and_the_look_ends_with_the_last(stand):
    lines = [f"- line {n} " + "x" * 90 + "\n" for n in range(PART_CHARS // 40)]  # two and a half parts
    lines[0], lines[-1] = "- first tea\n", "- last tea\n"
    path = stand.note("m1", "".join(lines))
    item = stand.words("tea")
    parts = 0
    while (look := stand.begin()) is not None:
        parts += 1
        assert len(stand.forgetting.prompt(look)) < PART_CHARS + 2000
        assert stand.states(item) == {"m1": "waiting"}
        assert path.read_text() == "".join(lines)  # nothing goes before the last part
        stand.forgetting.name(look, [[*at, 1] for at in stand.numbered(look, "tea")])
        stand.end(look)
    assert parts == 3
    assert path.read_text() == "".join(lines[1:-1])
    assert stand.states(item) == {"m1": "cleaned"}


def test_a_line_longer_than_a_part_is_a_part_of_its_own(stand):
    path = stand.note("m1", "short\n" + "y" * (PART_CHARS + 5) + " tea\nlast\n")
    stand.words("tea")
    stand.look("tea")
    assert path.read_text() == "short\nlast\n"


def test_a_look_takes_so_many_things_and_the_rest_wait(stand):
    stand.note("m1", "a note\n")
    items = [stand.words(f"thing {n}") for n in range(THINGS + 1)]
    stand.forgetting.name(look := stand.begin(), [])
    stand.end(look)
    assert [stand.states(item)["m1"] for item in items] == ["cleaned"] * THINGS + ["waiting"]


def test_a_forget_made_during_a_look_waits_for_the_next(stand):
    path = stand.note("m1", "- likes tea\n- has a dog\n")
    tea = stand.words("tea")
    look = stand.begin()
    dog = stand.words("dog")
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.end(look)
    assert (stand.states(tea), stand.states(dog)) == ({"m1": "cleaned"}, {"m1": "waiting"})
    stand.look("dog")
    assert path.read_text() == ""


def test_a_line_named_for_two_things_returns_with_the_last_undo(stand):
    path = stand.note("m1", "- the dog drinks tea\n")
    tea, dog = stand.words("tea"), stand.words("dog")
    stand.look("tea", "dog")
    assert stand.undo(tea) == 0
    assert path.read_text() == ""
    assert stand.undo(dog) == 1
    assert path.read_text() == "- the dog drinks tea\n"


def test_two_members_notes_never_meet_in_one_prompt(stand):
    stand.note("m1", "tea of Ann\n")
    stand.note("m2", "tea of Bob\n")
    stand.words("tea", space="shared")
    prompts = []
    while (look := stand.begin()) is not None:
        prompts.append(stand.forgetting.prompt(look))
        stand.forgetting.name(look, [])
        stand.end(look)
    assert [("of Ann" in text, "of Bob" in text) for text in prompts] == [(True, False), (False, True)]


# ---- when something goes wrong ---------------------------------------------------------------------------------------
def test_an_undo_while_the_job_runs_removes_nothing(stand):
    path = stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    look = stand.begin()
    assert stand.undo(item) == 0
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.end(look)
    assert path.read_text() == "- likes tea\n"
    assert stand.states(item) == {"m1": "undone"}


def test_a_new_try_starts_empty_and_a_second_call_adds(stand):
    path = stand.note("m1", "- likes tea\n- tea at five\n- lives by the river\n")
    stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 3, 1]])
    stand.end(look, "queued")
    assert stand.begin() == look
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.forgetting.name(look, [[1, 2, 1]])
    stand.end(look)
    assert path.read_text() == "- lives by the river\n"


def test_a_row_that_failed_is_tried_each_night_and_told_once(stand):
    path = stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.end(stand.begin(), "failed")
    assert stand.states(item) == {"m1": "failed"}
    assert stand.forgetting.untold() == [(item, "p-a")]
    stand.forgetting.told(item)
    assert stand.begin() is None
    stand.clock.now += NIGHT_SECONDS
    stand.end(stand.begin(), "failed")
    assert stand.forgetting.untold() == []
    stand.clock.now += NIGHT_SECONDS
    stand.look("tea")
    assert path.read_text() == ""
    assert stand.states(item) == {"m1": "cleaned"}


def test_two_members_rows_that_failed_are_told_as_one(stand):
    stand.note("m1", "tea\n")
    stand.note("m2", "tea\n")
    item = stand.words("tea", asker=B, space="shared")
    for _ in range(2):
        stand.end(stand.begin(), "failed")
    assert stand.forgetting.untold() == [(item, "p-b")]
    assert stand.forgetting.failed() == 2


def test_a_look_waits_for_a_flush_of_that_member_only(stand):
    stand.note("m1", "tea\n")
    stand.note("m2", "tea\n")
    stand.words("tea", space="shared")
    stand.busy.add("m1")
    look = stand.begin()
    assert stand.conn.execute("SELECT agent FROM note_look WHERE id = ?", (look,)).fetchone()[0] == "m2"


def test_a_start_begins_an_unfinished_look_anew(stand):
    path = stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.start()
    assert path.read_text() == "- likes tea\n"
    assert stand.states(item) == {"m1": "waiting"}
    stand.look("tea")
    assert path.read_text() == ""


@pytest.mark.parametrize("cut", ["before the file changed", "after the file changed"])
def test_a_crash_at_the_removal_is_made_good_by_a_new_look_and_loses_no_undo(stand, monkeypatch, cut):
    from klepa_core import forgetting

    path = stand.note("m1", "- likes tea\n- more\n")
    item = stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1]])
    replace = forgetting.replace_atomically

    def crash(target, data, **more):
        if cut == "after the file changed":
            replace(target, data, **more)
        raise KeyboardInterrupt

    monkeypatch.setattr(forgetting, "replace_atomically", crash)
    with pytest.raises(KeyboardInterrupt):
        stand.end(look)
    monkeypatch.setattr(forgetting, "replace_atomically", replace)
    stand.start()
    assert stand.states(item) == {"m1": "waiting"}
    stand.look("tea")
    assert path.read_text() == "- more\n"
    assert stand.undo(item) == 1
    assert path.read_text() == "- more\n- likes tea\n"


def test_a_start_of_core_changes_no_note(stand):
    path = stand.note("m1", "Bike lock\n- 1234\nBank\n- 1234\n")
    stand.words("bike lock code")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 2, 1]])
    stand.end(look)
    left = path.read_bytes()
    stand.start()
    assert stand.begin() is None
    assert path.read_bytes() == left == b"Bike lock\nBank\n- 1234\n"


def test_no_note_is_kept_beside_the_lines_that_went(stand):
    stand.note("m1", "- likes tea\n- a private line\n")
    stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.end(look)
    assert "private" not in "\n".join(stand.conn.iterdump())


# ---- what else happens to the notes ----------------------------------------------------------------------------------
@pytest.fixture
def flush(monkeypatch):
    """OpenClaw's flush adds a line to a note right before Core puts its own new file in place, once."""
    from klepa_core import forgetting

    replace, left = forgetting.replace_atomically, []

    def late(target, data, **more):
        if left:
            with target.open("a") as handle:
                handle.write(left.pop())
        return replace(target, data, **more)

    monkeypatch.setattr(forgetting, "replace_atomically", late)
    return left.append


def test_a_line_a_flush_adds_during_the_removal_stays(stand, flush):
    path = stand.note("m1", "- likes tea\n- more\n")
    stand.words("tea")
    flush("- just noted\n")
    stand.look("tea")
    assert path.read_text() == "- more\n- just noted\n"


def test_a_line_a_flush_adds_during_an_undo_stays(stand, flush):
    path = stand.note("m1", "- likes tea\n- more\n")
    item = stand.words("tea")
    stand.look("tea")
    flush("- just noted\n")
    assert stand.undo(item) == 1
    assert path.read_text() == "- more\n- just noted\n- likes tea\n"


def test_a_named_line_rewritten_during_the_removal_does_not_come_back_with_an_undo(stand, monkeypatch):
    from klepa_core import forgetting

    path = stand.note("m1", "- likes tea\n- tea at five\n")
    item = stand.words("tea")
    replace, first = forgetting.replace_atomically, [True]

    def late(target, data, **more):
        if first and first.pop():
            path.write_text("- likes coffee now\n- tea at five\n")
        return replace(target, data, **more)

    monkeypatch.setattr(forgetting, "replace_atomically", late)
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1], [1, 2, 1]])
    stand.end(look)
    assert path.read_text() == "- likes coffee now\n"
    assert stand.undo(item) == 1
    assert path.read_text() == "- likes coffee now\n- tea at five\n"


def test_an_undo_that_cannot_write_a_note_keeps_its_lines_for_another(stand):
    path = stand.note("m1", "- likes tea\n- more\n")
    item = stand.words("tea")
    stand.look("tea")
    path.write_bytes(b"\xff\n")
    assert stand.undo(item) == 0
    assert path.read_bytes() == b"\xff\n"
    path.write_text("- more\n")
    assert stand.undo(item) == 1
    assert path.read_text() == "- more\n- likes tea\n"
    path.write_text("- more\n")  # the person took it out by hand
    assert stand.undo(item) == 0


def test_an_undo_makes_the_notes_folder_again(stand):
    path = stand.note("m1", "- likes tea\n", "memory/2026-12-01.md")
    item = stand.words("tea")
    stand.look("tea")
    path.unlink()
    path.parent.rmdir()
    assert stand.undo(item) == 1
    assert path.read_text() == "- likes tea\n"


def test_a_note_that_cannot_be_read_does_not_count_as_cleaned(stand):
    path = stand.note("m1", "")
    path.write_bytes(b"- likes tea \xff\n")
    other = stand.note("m1", "- tea at five\n", "memory/2026-12-01.md")
    item = stand.words("tea")
    stand.look("tea")
    assert other.read_text() == ""  # what can be done is done
    assert stand.states(item) == {"m1": "failed"}
    path.write_text("- likes tea\n")
    stand.clock.now += NIGHT_SECONDS
    stand.look("tea")
    assert stand.states(item) == {"m1": "cleaned"}


def test_asked_again_after_the_look_it_goes_through_the_notes_again(stand):
    path = stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.look("tea")
    path.write_text("- tea again\n")
    stand.words("tea")
    assert stand.states(item) == {"m1": "waiting"}
    stand.look("tea")
    assert path.read_text() == ""
    assert stand.undo(item) == 2  # what both looks took


@pytest.mark.parametrize("first", ["tea", "drink"])
def test_equal_lines_two_looks_took_both_come_back(stand, first):
    path = stand.note("m1", "- tea\n- tea\n")
    items = {"tea": stand.words("tea")}
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.end(look)
    items["drink"] = stand.words("drink")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1]])
    stand.end(look)
    assert path.read_text() == ""
    assert stand.undo(items.pop(first)) == 1
    assert stand.undo(items.popitem()[1]) == 1
    assert path.read_text() == "- tea\n- tea\n"


def test_nothing_is_shown_once_everything_is_undone(stand):
    stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.end(stand.begin(), "queued")
    stand.undo(item)
    assert stand.begin() is None


def test_a_facts_earlier_values_are_looked_for_too(stand):
    stand.conn.execute("PRAGMA foreign_keys = OFF")
    for version, value, after in ((1, "1234", 2), (2, "4711", None)):
        stand.conn.execute(
            "INSERT INTO fact(id, key, version, space_id, statement, field_value, source_kind, quote, status, "
            "superseded_by, derived_under_external, created_by, created_at) "
            "VALUES (?, 'k', ?, 'shared', ?, ?, 'message', ?, 'hidden', ?, 0, 'p-a', '')",
            (version, version, f"the code is {value}", value, f"it is {value}", after),
        )
    stand.note("m1", "gate 1234\ngate 4711\n")
    with transaction(stand.conn):
        stand.forgetting.open("fact:k", A.person_id, "personal:p-a")
    prompt = stand.forgetting.prompt(stand.begin())
    assert "the code is 4711" in prompt
    assert "the code is 1234" in prompt
    assert "*1: gate 1234\n*2: gate 4711" in prompt


def test_a_line_stays_out_while_its_thing_is_forgotten_a_second_time(stand):
    path = stand.note("m1", "- the dog drinks tea\n")
    tea, dog = stand.words("tea"), stand.words("dog")
    stand.look("tea", "dog")
    stand.undo(tea)
    stand.words("tea")
    assert stand.undo(dog) == 0
    assert path.read_text() == ""
    assert stand.undo(tea) == 1
    assert path.read_text() == "- the dog drinks tea\n"


def test_a_workspace_that_became_a_link_is_not_written_through(stand, tmp_path):
    path = stand.note("m1", "- likes tea\n", "memory/2026-12-01.md")
    stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[1, 1, 1]])
    workspace = path.parent.parent
    workspace.rename(tmp_path / "elsewhere")
    workspace.symlink_to(tmp_path / "elsewhere")
    stand.end(look)
    assert (tmp_path / "elsewhere/memory/2026-12-01.md").read_text() == "- likes tea\n"


def test_asked_again_the_talk_has_its_reset_still_to_come(stand):
    stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.end(stand.begin(), "failed")
    stand.conn.execute("UPDATE note_forget SET reset_at = 1")
    stand.words("tea")
    stand.look("tea")
    assert stand.states(item) == {"m1": "cleaned"}


# ---- a session that was not there (host/forgetreset.py) --------------------------------------------------------------
TALK, TOPIC = "agent:m1:telegram:direct:1", "agent:m1:telegram:direct:1:thread:1:9"


def absent(stand):
    return {f"agent:m1:{row[0]}": row[1] for row in stand.conn.execute("SELECT talk, since FROM talk_absent")}


def through(stand, text="tea", *, reset=True):
    """A forget that is at its end: its talk began anew, and its notes were looked through twice."""
    stand.note("m1", "- a line\n")
    item = stand.words(text)
    stand.look()
    if reset:
        stand.forgetting.begun_anew("m1", stand.forgetting.owes_reset("m1"), ())
        stand.look()
    return item


def test_a_session_that_is_there_again_owes_a_reset_only_for_what_was_forgotten_since(stand):
    before = through(stand, "plums")
    stand.clock.now += 1
    stand.forgetting.absent("m1", [TALK, TOPIC])
    since = stand.clock.now
    assert stand.forgetting.appeared("m1", [TALK]) == []
    assert absent(stand) == {TOPIC: since}  # it is there, and nothing was forgotten since
    stand.clock.now += 1
    after = through(stand)
    stand.forgetting.absent("m1", [TOPIC])
    assert absent(stand) == {TOPIC: since}  # it stays as old as it is
    assert stand.forgetting.appeared("m1", [TALK, TOPIC]) == [TOPIC]
    assert stand.forgetting.appeared("m1", []) == []
    assert stand.forgetting.struck("m1", [TOPIC]) is True
    assert (stand.states(before), stand.states(after)) == ({"m1": "done"}, {"m1": "reset"})
    assert absent(stand) == {}
    stand.look()
    assert stand.states(after) == {"m1": "done"}


def test_a_session_waits_for_the_reset_a_forget_has_still_to_come(stand):
    stand.note("m1", "- a line\n")
    stand.forgetting.absent("m1", [TALK])
    stand.words("tea")
    assert stand.forgetting.appeared("m1", [TALK]) == []
    assert set(absent(stand)) == {TALK}
    stand.look()
    stand.forgetting.begun_anew("m1", stand.forgetting.owes_reset("m1"), [TALK])
    assert absent(stand) == {}


def test_what_was_undone_since_needs_no_reset(stand):
    stand.forgetting.absent("m1", [TALK])
    stand.undo(through(stand))
    assert stand.forgetting.appeared("m1", [TALK]) == []
    assert absent(stand) == {}


def test_the_same_thing_forgotten_twice_is_looked_for_once_more_only_once(stand):
    stand.forgetting.absent("m1", [TALK])
    item = through(stand)
    through(stand)
    assert stand.forgetting.struck("m1", [TALK]) is True
    states = [row[0] for row in stand.conn.execute("SELECT state FROM note_forget WHERE item = ? ORDER BY id", (item,))]
    assert states == ["done", "reset"]


def test_a_thing_that_is_forgotten_anew_just_now_has_its_own_look(stand):
    stand.forgetting.absent("m1", [TALK, TOPIC])
    item = through(stand)
    stand.words("tea")  # in force again
    assert stand.forgetting.struck("m1", [TALK]) is False
    states = [row[0] for row in stand.conn.execute("SELECT state FROM note_forget WHERE item = ? ORDER BY id", (item,))]
    assert states == ["done", "waiting"]


def test_one_sessions_reset_is_not_the_whole_talks(stand):
    """The ledger resets one topic: the other may still hold the words."""
    item = through(stand, reset=False)
    stand.conn.execute("UPDATE note_forget SET away = 1")
    stand.forgetting.absent("m1", [TOPIC])
    assert stand.forgetting.struck("m1", [TOPIC]) is False
    assert stand.states(item) == {"m1": "cleaned"}
    assert stand.forgetting.away("m1")


def test_a_members_sessions_are_kept_while_a_forget_of_theirs_is_not_undone(stand):
    assert not stand.forgetting.keeps("m1")
    item = stand.words("tea")
    for state in ("waiting", "cleaned", "reset", "asked", "failed", "done"):
        stand.conn.execute("UPDATE note_forget SET state = ?", (state,))
        assert stand.forgetting.keeps("m1"), state
    assert not stand.forgetting.keeps("m2")
    stand.undo(item)
    assert not stand.forgetting.keeps("m1")


# ---- what was forgotten before the notes were looked at at all -------------------------------------------------------
def test_the_migration_opens_rows_for_what_people_hid_before(core_db):
    """They were told that it is forgotten, and their notes may still say it. Only what a person hid, and only while it
    is hidden: a thing shown again, told anew, hidden by a new text of its record, or gone is left alone."""
    _, conn, _ = core_db
    for k, person in ((1, "p-a"), (2, "p-b")):
        conn.execute("INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k))

    def fact(key, status, *acts, space="shared"):
        conn.execute(
            "INSERT INTO fact(key, version, space_id, statement, source_kind, quote, status, derived_under_external, "
            "created_by, created_at) VALUES (?, 1, ?, ?, 'message', '', ?, 0, 'p-b', 0)",
            (key, space, key, status),
        )
        for act in acts:
            journalled(f"fact:{key}", act, space)

    def journalled(item, act, space):
        conn.execute(
            "INSERT INTO privacy_journal(at, action, item, space_id, person_id, prev, hash, signature) "
            "VALUES ('t', ?, ?, ?, 'p-b', '', '', '')",
            (act, item, space),
        )

    fact("shared", "hidden", "hide", "unhide", "hide")
    fact("private", "hidden", "hide", space="personal:p-b")
    fact("shown-again", "confirmed", "hide", "unhide")
    fact("told-anew", "confirmed", "hide")
    fact("retired", "hidden")
    fact("asked-now", "hidden", "hide")
    journalled("fact:gone", "hide", "shared")
    conn.execute(
        "INSERT INTO habit(id, person_id, kind, value, quote, source_chat_id, source_message_id, status, created_at) "
        "VALUES (5, 'p-b', 'tone', 'dry', '', 0, 0, 'hidden', 0)"
    )
    journalled("habit:5", "hide", "personal:p-b")
    conn.execute(
        "INSERT INTO note_forget(item, asker, agent, state, created_at, changed_at) "
        "VALUES ('fact:asked-now', 'p-b', 'm1', 'done', 0, 0)"
    )
    conn.execute("DROP TABLE talk_absent")
    conn.execute("DELETE FROM schema_version WHERE version = 53")
    assert db.migrate(conn) == 53
    rows = conn.execute(
        "SELECT item, agent, state, asker, told_at IS NOT NULL FROM note_forget WHERE item != 'fact:asked-now'"
    )
    assert [tuple(row) for row in rows] == [
        ("fact:shared", "m1", "waiting", "p-b", 1),  # nobody is told of something of weeks ago
        ("fact:shared", "m2", "waiting", "p-b", 1),
        ("fact:private", "m2", "waiting", "p-b", 1),
        ("habit:5", "m2", "waiting", "p-b", 1),
    ]


# ---- after a restore (what it makes of the rows: test_restore.py) ----------------------------------------------------
def restored(stand, *items):
    for item in items:
        stand.conn.execute("UPDATE note_forget SET restored = 1, reset_at = 1 WHERE item = ?", (item,))


def test_after_a_restore_the_notes_are_off_until_every_thing_was_looked_for(stand):
    stand.note("m1", "- likes tea\n")
    items = [stand.words(f"thing {n}") for n in range(THINGS + 1)]
    restored(stand, *items)
    assert (stand.forgetting.notes_off("m1"), stand.forgetting.notes_off("m2")) == (True, False)
    stand.forgetting.name(look := stand.begin(), [])
    stand.end(look)
    assert stand.forgetting.notes_off("m1")  # one still waits
    stand.forgetting.name(look := stand.begin(), [])
    stand.end(look)
    assert not stand.forgetting.notes_off("m1")
    stand.words("thing 0")  # asked for once more: an ordinary forget
    assert not stand.forgetting.notes_off("m1")


def test_a_look_after_a_restore_that_keeps_failing_keeps_the_notes_off_and_alerts(stand):
    alerts = []
    stand.forgetting.alert = lambda: alerts.append(stand.conn.in_transaction)
    stand.note("m1", "- likes tea\n")
    plain = stand.words("dog")
    stand.end(stand.begin(), "failed")
    assert alerts == []
    stand.undo(plain)
    restored(stand, stand.words("tea"))
    stand.end(stand.begin(), "failed")
    assert (alerts, stand.forgetting.notes_off("m1")) == ([False], True)  # the alert has a transaction of its own
    stand.clock.now += NIGHT_SECONDS + 1
    stand.look("tea")
    assert not stand.forgetting.notes_off("m1")


def test_an_undo_ends_it_too(stand):
    stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    restored(stand, item)
    stand.undo(item)
    assert not stand.forgetting.notes_off("m1")


def test_no_look_starts_before_the_restore_began_the_talks_anew(stand):
    stand.note("m1", "- likes tea\n")
    stand.words("tea")
    held = [True]
    stand.forgetting.held = lambda: held[0]
    assert stand.begin() is None
    held[0] = False
    assert stand.begin() is not None


def test_an_undo_whose_note_cannot_be_written_fails_as_a_whole(stand, monkeypatch):
    """The person hears that it did not work, and can ask again: nothing is closed."""
    path = stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.look("tea")

    def full(*args, **kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patched:
        patched.setattr("klepa_core.forgetting.replace_atomically", full)
        with pytest.raises(OSError, match="no space"):
            stand.undo(item)
    states = [row[0] for row in stand.conn.execute("SELECT state FROM note_forget WHERE item = ?", (item,))]
    assert states == ["cleaned"]
    stand.undo(item)
    assert "likes tea" in path.read_text()


# ---- the search still knows the line ---------------------------------------------------------------------------------
def unproven(stand):
    return {agent: [row["line"] for row in rows] for agent, rows in stand.forgetting.unproven().items()}


def test_the_notes_search_is_off_from_a_lines_removal_until_it_is_proven_gone(stand):
    """OpenClaw's index knows a line for a while after it left its file, over a restart of Core too."""
    stand.note("m1", "- likes tea\n")
    stand.note("m2", "- likes plums\n")
    stand.words("tea")
    assert not stand.forgetting.search_off("m1")
    stand.look("tea")
    assert (stand.forgetting.search_off("m1"), stand.forgetting.search_off("m2")) == (True, False)
    stand.start()
    assert stand.forgetting.search_off("m1")
    assert unproven(stand) == {}  # too fresh: the index may not have noticed
    stand.clock.now += SETTLE_SECONDS
    assert unproven(stand) == {"m1": ["- likes tea"]}
    stand.forgetting.unfound(stand.forgetting.unproven()["m1"])
    assert (stand.forgetting.search_off("m1"), unproven(stand)) == (False, {})


def test_the_search_is_off_before_the_line_leaves_the_file(stand, monkeypatch):
    stand.note("m1", "- likes tea\n")
    stand.words("tea")
    seen = []
    whole = forgetting_module.replace_atomically

    def replacing(*args, **kwargs):
        seen.append(stand.forgetting.search_off("m1"))
        return whole(*args, **kwargs)

    monkeypatch.setattr(forgetting_module, "replace_atomically", replacing)
    stand.look("tea")
    assert seen == [True]


def test_a_line_taken_out_again_after_its_proof_needs_another(stand, monkeypatch):
    """Core stopped between its record and the note's change; the index was asked while the line still stood."""
    stand.note("m1", "- likes tea\n")
    stand.words("tea")
    look = stand.begin()
    stand.forgetting.name(look, [[*at, 1] for at in stand.numbered(look, "tea")])

    def stopped(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(forgetting_module, "replace_atomically", stopped)
        with pytest.raises(KeyboardInterrupt):
            stand.end(look)
    stand.clock.now += SETTLE_SECONDS
    stand.forgetting.unfound(stand.forgetting.unproven()["m1"])
    assert not stand.forgetting.search_off("m1")
    stand.start()
    stand.look("tea")
    assert stand.path("m1").read_text() == ""
    assert stand.forgetting.search_off("m1")


def test_an_undo_needs_no_proof(stand):
    stand.note("m1", "- likes tea\n")
    item = stand.words("tea")
    stand.look("tea")
    stand.undo(item)
    stand.clock.now += SETTLE_SECONDS
    assert (stand.forgetting.search_off("m1"), unproven(stand)) == (False, {})


def test_a_leavers_line_waits_for_them(stand):
    """The gateway has no agent of theirs to ask; their search is off when they are back."""
    stand.note("m7", "- likes tea\n")
    stand.words("tea", space="shared")
    while (look := stand.begin()) is not None:
        stand.forgetting.name(look, [[*at, 1] for at in stand.numbered(look, "tea")])
        stand.end(look)
    stand.clock.now += SETTLE_SECONDS
    assert stand.path("m7").read_text() == ""
    assert (stand.forgetting.search_off("m7"), unproven(stand)) == (True, {})
    stand.forgetting.members = [A.person_id, B.person_id, GONE.person_id]
    assert unproven(stand) == {"m7": ["- likes tea"]}


def test_a_line_stands_only_as_itself(stand):
    stand.note("m1", "- likes tea with milk\n")
    stand.note("m1", "  - plums \n", "memory/2026-12-01.md")
    assert not stand.forgetting.stands("m1", "- likes tea")
    assert stand.forgetting.stands("m1", "- plums")
    assert not stand.forgetting.stands("m2", "- plums")


def test_a_long_line_is_known_by_its_beginning():
    line = "x" * ASKED
    assert same_line(line + "a", f"  {line}b")
    assert not same_line(line, line[:-1])
