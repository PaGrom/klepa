"""Reminders in the model's words (2026-12-18): each message of a firing is written by a turn at the moment it fires;
Core's template goes when no words come in time, and nothing goes twice."""

import json
from datetime import date, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core.recurrence import Rule
from klepa_core.reminders import WORDS_SECONDS, ReminderRefused
from test_reader import box as box
from test_reminders import at, make, sent
from test_reminders import setup as setup
from test_until_done import delivered, on_message


@pytest.fixture
def lively(setup):
    reminders, conn, clock, cfg = setup
    reminders.words = True
    return reminders, conn, clock, cfg


def words(conn):
    return conn.execute("SELECT * FROM reminder_words ORDER BY id").fetchall()


def test_a_firing_asks_for_words_per_recipient_and_sends_nothing_yet(lively):
    reminders, conn, clock, _ = lively
    make(reminders, creator="member", recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    assert reminders.fire_due() == 1
    assert sent(conn) == []
    rows = words(conn)
    assert [(row["person_id"], row["repeat_n"], row["state"]) for row in rows] == [
        ("owner", 0, "queued"),
        ("member", 0, "queued"),
    ]
    assert rows[0]["fallback"] == "Reminder: pay the bill\nfrom Member"
    facts = json.loads(rows[0]["facts"])
    assert facts["text"] == "pay the bill"
    assert facts["to"] == "Owner"
    assert facts["set_by"] == "Member"
    assert facts["repeat"] == 0
    other = json.loads(rows[1]["facts"])
    assert other["set_by"] is None  # their own
    assert other["also_to"] == ["Owner"]


def test_the_words_go_once_with_the_buttons(lively):
    reminders, conn, clock, _ = lively
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    row = words(conn)[0]["id"]
    reminders.say(row, "Owner, time to pay the bill")
    assert [(chat, text) for chat, text, _ in sent(conn)] == [(OWNER, "Owner, time to pay the bill")]
    payload = json.loads(conn.execute("SELECT payload FROM outbound").fetchone()[0])
    assert len(payload["reply_markup"]["inline_keyboard"][0]) == 2
    assert words(conn)[0]["state"] == "said"
    with pytest.raises(ReminderRefused):
        reminders.say(row, "again")
    assert reminders.fall_back_due() == 0
    assert len(sent(conn)) == 1


def test_no_words_in_time_and_the_template_goes(lively):
    reminders, conn, clock, _ = lively
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    assert reminders.fall_back_due() == 0
    clock.now += WORDS_SECONDS
    assert reminders.fall_back_due() == 1
    assert [(chat, text) for chat, text, _ in sent(conn)] == [(OWNER, "Reminder: pay the bill")]
    assert words(conn)[0]["state"] == "fallback"
    with pytest.raises(ReminderRefused):
        reminders.say(words(conn)[0]["id"], "late words")
    assert len(sent(conn)) == 1


def test_a_reminder_cancelled_before_its_words_sends_nothing(lively):
    reminders, conn, clock, _ = lively
    created = make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.cancel("owner", created.id)
    with pytest.raises(ReminderRefused):
        reminders.say(words(conn)[0]["id"], "too late")
    clock.now += WORDS_SECONDS
    reminders.fall_back_due()
    assert sent(conn) == []
    assert words(conn)[0]["state"] == "dropped"


def test_a_repeat_asks_for_new_words(lively):
    reminders, conn, clock, _ = lively
    make(reminders, start=date(2027, 1, 15), when=time(10))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.say(words(conn)[0]["id"], "first")
    at(clock, 2027, 1, 15, 11, 0, 30)
    assert reminders.repeat_due() == 1
    second = words(conn)[1]
    assert (second["repeat_n"], second["state"]) == (1, "queued")
    assert json.loads(second["facts"])["repeat"] == 1
    reminders.say(second["id"], "second")
    assert [text for _, text, _ in sent(conn)] == ["first", "second"]


def test_without_words_the_template_goes_at_once(setup):
    reminders, conn, clock, _ = setup
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    assert [chat for chat, _, _ in sent(conn)] == [OWNER, MEMBER]
    assert words(conn) == []


# ---- the turn's tool -------------------------------------------------------------------------------------------------
@pytest.fixture
def tbox(box, core_db):
    from datetime import time as tod

    from klepa_core.events import EventLog
    from klepa_core.reminders import Reminders
    from test_reminders import ZONE

    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from helpers import Clock
    from test_tools import NOW

    box.reminder_clock = clock = Clock()
    clock.now = NOW
    box.reminders = Reminders(conn, box.outbox, cfg.locale, members, ZONE, (tod(23), tod(8)), True, EventLog(conn),
                              clock=clock)  # fmt: skip
    box.reminders.words = True
    return box


def words_turn(box, run_id="job-say"):
    from datetime import datetime

    from helpers import reader_of
    from test_reminders import ZONE
    from test_tools import NOW

    start = datetime.fromtimestamp(NOW + 120, ZONE)
    make(box.reminders, start=start.date(), when=start.time().replace(second=0, microsecond=0))
    box.reminder_clock.now = NOW + 180
    assert box.reminders.fire_due() == 1
    words = box.conn.execute("SELECT id FROM reminder_words").fetchone()[0]
    peer = reader_of("personal:owner")
    message = box.conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, (SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message), ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    box.conn.execute("UPDATE reminder_words SET host_message_id = ?, state = 'running' WHERE id = ?", (message, words))
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, peer, peer, NOW, message, NOW, NOW + 600),
    )
    return words


def test_a_words_turn_says_the_reminder_once(tbox):
    from test_tools import signed

    words_turn(tbox)
    params = {"text": "Owner, it is time to pay the bill"}
    assert tbox.call("say_reminder", signed("say_reminder", params, "job-say", "c1")) == {"status": "sent"}
    assert [text for _, text, _ in sent(tbox.conn)] == ["Owner, it is time to pay the bill"]
    with pytest.raises(Exception, match=r"went already|is over"):
        tbox.call("say_reminder", signed("say_reminder", params, "job-say", "c2"))


@pytest.mark.parametrize("text", ["", "   ", "x" * 1001])
def test_a_words_turn_says_one_short_message(tbox, text):
    from klepa_core.host.tools import ToolRefused
    from test_tools import signed

    words_turn(tbox)
    with pytest.raises(ToolRefused):
        tbox.call("say_reminder", signed("say_reminder", {"text": text}, "job-say", "c1"))
    assert sent(tbox.conn) == []


@pytest.mark.parametrize(("tool", "params"), [("get", {"id": "ev-1"}), ("week", {}), ("search", {"query": "x"})])
def test_a_words_turn_may_only_say(tbox, tool, params):
    from klepa_core.host.tools import ToolRefused
    from test_tools import signed

    words_turn(tbox)
    with pytest.raises(ToolRefused, match="a reminder's turn may only say it"):
        tbox.call(tool, signed(tool, params, "job-say", "c1"))


def test_say_reminder_only_in_a_words_turn(tbox):
    from klepa_core.host.tools import ToolRefused
    from test_tools import issue, signed

    issue(tbox.conn, OWNER, "talk-1")
    with pytest.raises(ToolRefused, match="only a reminder's turn says it"):
        tbox.call("say_reminder", signed("say_reminder", {"text": "hi"}, "talk-1", "c1"))


# ---- review of #439 ------------------------------------------------------------------------------------------------
def test_a_reminder_done_before_its_words_sends_nothing(lively):
    reminders, conn, clock, _ = lively
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    firing = conn.execute("SELECT r.item_id, f.item_occurrence FROM reminder_firing f JOIN reminder r "
                          "ON r.id = f.reminder_id").fetchone()  # fmt: skip
    reminders.close_occurrence(int(firing[0]), str(firing[1]), "member", clock(), by_klepa=False)
    with pytest.raises(ReminderRefused):
        reminders.say(words(conn)[0]["id"], "too late")
    assert sent(conn) == []


def test_a_reminder_moved_before_its_words_sends_nothing(lively):
    reminders, conn, clock, _ = lively
    created = make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.move("owner", created.id, date(2027, 1, 16), time(12))
    clock.now += WORDS_SECONDS
    reminders.fall_back_due()
    assert sent(conn) == []
    assert words(conn)[0]["state"] == "dropped"


def test_a_firing_a_newer_one_followed_sends_nothing(lively):
    """Its words came late: the next occurrence is already out, with its own buttons."""
    reminders, conn, clock, _ = lively
    make(reminders, rule=Rule("daily"), until_done=False)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    first, second = words(conn)
    with pytest.raises(ReminderRefused):
        reminders.say(first["id"], "yesterday's")
    reminders.say(second["id"], "today's")
    assert [text for _, text, _ in sent(conn)] == ["today's"]


def test_a_recipient_no_longer_a_member_drops_the_message(lively):
    reminders, conn, clock, _ = lively
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.members = {key: value for key, value in reminders.members.items() if key != "member"}
    clock.now += WORDS_SECONDS
    assert reminders.fall_back_due() == 1
    assert [chat for chat, _, _ in sent(conn)] == [OWNER]
    assert [row["state"] for row in words(conn)] == ["fallback", "dropped"]


def test_the_reminders_loop_sends_the_template_when_the_voice_is_stuck(lively):
    reminders, conn, clock, _ = lively
    make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.step()
    assert sent(conn) == []
    clock.now += WORDS_SECONDS
    reminders.step()
    assert [text for _, text, _ in sent(conn)] == ["Reminder: pay the bill"]


def test_a_repeat_of_an_older_firing_asked_for_again_still_goes(lively):
    """Re-review of #439, N1: yesterday's occurrence comes again after today's fired (its done undone); only a firing
    made after a message supersedes it."""
    reminders, conn, clock, _ = lively
    make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    reminders.say(words(conn)[0]["id"], "yesterday's")
    at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    reminders.say(words(conn)[1]["id"], "today's")
    first = conn.execute("SELECT id FROM reminder_firing ORDER BY id").fetchone()[0]
    conn.execute("UPDATE reminder_firing SET next_repeat_at = ? WHERE id = ?", (clock() + 60, first))
    clock.now += 61
    assert reminders.repeat_due() == 1
    again = words(conn)[-1]
    assert (again["firing_id"], again["repeat_n"]) == (first, 1)
    reminders.say(again["id"], "yesterday's, again")
    assert [text for _, text, _ in sent(conn)] == ["yesterday's", "today's", "yesterday's, again"]


def test_a_done_while_the_next_repeats_words_are_written_marks_the_message_before(lively):
    """#440: the repeat's message never goes, so the one on the other's screen says who did it."""
    reminders, conn, clock, _ = lively
    make(reminders, recipients=("owner", "member"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    for row in words(conn):
        reminders.say(row["id"], "the bill")
    delivered(conn, "reminder:1:owner", 500)
    delivered(conn, "reminder:1:member", 600)
    at(clock, 2027, 1, 15, 11, 0, 2)
    assert reminders.repeat_due() == 1
    assert on_message(conn, "reminder:1:owner") == ["✅ Done", "⏰ In an hour"]  # greyed: a new one is on its way
    reminders.done_item("member", 1, None, undo=False)
    assert on_message(conn, "reminder:1:owner")[0] == "✓ Member"
    assert on_message(conn, "reminder:1:member")[0] == "✓ Done"
    clock.now += WORDS_SECONDS
    reminders.fall_back_due()
    assert len(sent(conn)) == 2
