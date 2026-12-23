"""Bills PR 2b: a nudged bill reminds its one person two days before its due day and every morning from it until paid,
all of a person's bills of a morning in one message with a button per bill (design
2026-12-21-klepa-bills-and-summaries-design.md, R2.6, R3.4, R4.5, R5.1)."""

import json
from datetime import date, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters, periods
from klepa_core.buttons import button_id
from klepa_core.events import EventLog
from klepa_core.nudges import Nudges
from klepa_core.recurrence import Rule
from klepa_core.reminders import Reminders
from test_tools import NOW

ZONE = ZoneInfo("Europe/Berlin")  # NOW is Fri 2027-01-15 09:00 there
TODAY = date(2027, 1, 15)
QUIET = (time(23), time(8))
OWNER, MEMBER = 111111, 222222


@pytest.fixture
def scene(core_db):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from klepa_core.gatekeeper.outbox import Outbox

    clock = SimpleNamespace(now=NOW)
    events = EventLog(conn)
    outbox = Outbox(conn, None, events, bot="family")
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, QUIET, True, events, clock=lambda: clock.now)
    nudges = Nudges(conn, outbox, cfg.locale, members, reminders, events, clock=lambda: clock.now)
    return SimpleNamespace(conn=conn, nudges=nudges, locale=cfg.locale, clock=clock, outbox=outbox)


def bill(scene, text="pay heating", *, space="shared", creator="owner", source="document", nudge=1):
    """A monthly bill with no rows yet: the test adds the ones it needs."""
    item = matters.new_item(scene.conn, space_id=space, created_by=creator, text=text, on_date=date(2026, 10, 20),
                            rule=Rule("monthly", day=20), todo=True, kind="due", now=NOW,
                            source=source)  # fmt: skip
    matters.update_item(scene.conn, item, NOW, nudge=nudge)
    return item


def row(scene, item, due_on, *, label=None, state="open"):
    day = date.fromisoformat(due_on)
    ident = periods.add_row(scene.conn, item, day, day, label, "filing", NOW)
    scene.conn.execute("UPDATE due_period SET state = ? WHERE id = ?", (state, ident))
    return ident


def lines(scene, person):
    return [
        (int(line["item_id"]), json.loads(line["row_ids"]))
        for line in scene.conn.execute(
            "SELECT l.* FROM bill_nudge_line l JOIN bill_nudge n ON n.id = l.nudge_id WHERE n.person_id = ? "
            "ORDER BY l.id",
            (person,),
        )
    ]


def test_a_bill_is_nudged_two_days_before_and_from_its_day_on(scene):
    item = bill(scene)
    two_days = row(scene, item, "2027-01-17")
    row(scene, item, "2027-01-16")  # the day before: no
    today = row(scene, item, "2027-01-15")
    late = row(scene, item, "2027-01-03")
    row(scene, item, "2027-01-10", state="done")
    row(scene, item, "2027-01-30")  # far ahead: no
    assert {ident: [r["id"] for r in rows] for ident, rows in scene.nudges.due_rows("owner", TODAY).items()} == {
        item: [late, today, two_days]
    }


def test_one_line_per_bill_with_its_open_periods(scene):
    item = bill(scene, "pay electricity")
    december = row(scene, item, "2026-12-28", label="December")
    january = row(scene, item, "2027-01-15", label="January")
    assert scene.nudges.queue(TODAY.isoformat()) == 1
    assert lines(scene, "owner") == [(item, [december, january])]
    template = scene.conn.execute("SELECT template FROM bill_nudge").fetchone()[0]
    periods_named = scene.locale.text("nudge_and").join(["December", "January"])
    assert template.splitlines() == [
        scene.locale.text("nudge_header"),
        scene.locale.text("nudge_periods").format(text="pay electricity", periods=periods_named),
    ]


def test_each_person_gets_their_own_bills(scene):
    household = bill(scene, "pay heating", creator="member")
    personal = bill(scene, "pay my tax", space="personal:member", creator="member")
    row(scene, household, "2027-01-15")
    row(scene, personal, "2027-01-15")
    assert scene.nudges.queue(TODAY.isoformat()) == 2
    assert [item for item, _ in lines(scene, "owner")] == [household]
    assert [item for item, _ in lines(scene, "member")] == [personal]


def test_a_bill_not_kept_is_not_nudged(scene):
    cancelled = bill(scene, "pay old club")
    row(scene, cancelled, "2027-01-15")
    matters.set_state(scene.conn, cancelled, "cancelled", NOW)
    ended = bill(scene, "pay the old flat")
    scene.conn.execute("UPDATE item SET end_date = '2027-01-10' WHERE id = ?", (ended,))
    row(scene, ended, "2027-01-15")  # after its end
    closed = bill(scene, "pay the course")
    matter = matters.new_matter(scene.conn, space_id="shared", title="Course", notes="", created_by="owner", now=NOW)
    scene.conn.execute("UPDATE item SET matter_id = ? WHERE id = ?", (matter, closed))
    scene.conn.execute("UPDATE matter SET state = 'closed' WHERE id = ?", (matter,))
    row(scene, closed, "2027-01-15")
    plain = bill(scene, "renew the permit", nudge=0)
    row(scene, plain, "2027-01-15")
    assert scene.nudges.due_rows("owner", TODAY) == {}
    assert scene.nudges.queue(TODAY.isoformat()) == 0


def test_a_morning_is_queued_once(scene):
    item = bill(scene)
    row(scene, item, "2027-01-15")
    assert scene.nudges.queue(TODAY.isoformat()) == 1
    assert scene.nudges.queue(TODAY.isoformat()) == 0
    assert scene.conn.execute("SELECT COUNT(*) FROM bill_nudge").fetchone()[0] == 1


# ---- sending, and the press (Task 4) ---------------------------------------------------------------------------------
def messages(scene):
    """(chat, text, button labels) of each message sent."""
    out = []
    for r in scene.conn.execute("SELECT chat_id, payload FROM outbound WHERE method = 'sendMessage' ORDER BY id"):
        payload = json.loads(r[1])
        keyboard = (payload.get("reply_markup") or {}).get("inline_keyboard") or []
        out.append((r[0], payload["text"], [button["text"] for line in keyboard for button in line]))
    return out


def confirm(scene):
    scene.conn.execute(
        "UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id WHERE telegram_message_id IS NULL"
    )


def written(scene, text="Pay electricity and water today"):
    nudge = scene.conn.execute("SELECT id FROM bill_nudge").fetchone()[0]
    scene.conn.execute("UPDATE bill_nudge SET state = 'written', text = ? WHERE id = ?", (text, nudge))
    return nudge


def two_bills(scene):
    electricity = bill(scene, "pay electricity")
    december = row(scene, electricity, "2026-12-28", label="December")
    january = row(scene, electricity, "2027-01-15", label="January")
    water = bill(scene, "pay water")
    row(scene, water, "2027-01-17")
    scene.nudges.turns = True
    scene.nudges.queue(TODAY.isoformat())
    return electricity, december, january, water


def test_a_written_nudge_goes_with_a_button_per_bill(scene):
    two_bills(scene)
    written(scene)
    assert scene.nudges.send_pending() == 1
    [(chat, text, labels)] = messages(scene)
    assert chat == OWNER
    assert text.splitlines() == ["Pay electricity and water today", "", "1. pay electricity", "2. pay water"]
    paid = scene.locale.text("nudge_paid_button")
    assert labels == [paid.format(text=1), paid.format(text=2)]
    expires = {
        r[0] for r in scene.conn.execute("SELECT expires_at FROM button_action WHERE action LIKE 'nudge_paid:%'")
    }
    assert expires == {NOW + 24 * 3600}


def long_bills(scene, *names):
    for name in names:
        row(scene, bill(scene, name), "2027-01-17")
    scene.nudges.turns = True
    scene.nudges.queue(TODAY.isoformat())
    written(scene)
    scene.nudges.send_pending()
    [(_, text, labels)] = messages(scene)
    return text, labels


def test_a_bills_long_name_is_not_cut_on_its_button(scene):
    text, labels = long_bills(scene, "pay the bill of the Danube company for home internet")
    assert labels == [scene.locale.text("nudge_paid_alone")]
    assert text == "Pay electricity and water today"  # the written text, nothing added


def test_bills_with_long_names_are_numbered_under_the_nudge(scene):
    long, water = "pay the bill of the Danube company for home internet", "pay water"
    text, labels = long_bills(scene, long, water)
    paid = scene.locale.text("nudge_paid_button")
    assert labels == [paid.format(text=1), paid.format(text=2)]
    assert text.splitlines() == ["Pay electricity and water today", "", f"1. {long}", f"2. {water}"]


def test_bills_with_long_names_are_numbered_once_in_cores_own_text(scene):
    long, water = "pay the bill of the Danube company for home internet", "pay water"
    for name in (long, water):
        row(scene, bill(scene, name), "2027-01-17")
    scene.nudges.queue(TODAY.isoformat())
    scene.nudges.send_pending()
    [(_, text, _)] = messages(scene)
    assert text.splitlines() == [scene.locale.text("nudge_header"), f"1. {long}", f"2. {water}"]


def test_a_button_says_the_bill_is_paid_and_never_what_to_do(scene):
    """The owner, 2026-12-22: "✅ Pay the tax" under the morning's message read as if a press paid."""
    _, labels = long_bills(scene, "pay water")
    assert labels == [scene.locale.text("nudge_paid_alone")]
    assert "pay water" not in labels[0]


def test_a_nudge_not_written_in_ten_minutes_goes_as_its_template(scene):
    two_bills(scene)
    assert scene.nudges.send_pending() == 0  # the turn has its ten minutes
    scene.clock.now = NOW + 601
    assert scene.nudges.send_pending() == 1
    [(_, text, _)] = messages(scene)
    assert text.splitlines()[0] == scene.locale.text("nudge_header")


def test_no_nudge_in_quiet_hours(scene):
    two_bills(scene)
    written(scene)
    scene.clock.now = NOW + 14 * 3600  # 23:00
    assert scene.nudges.send_pending() == 0
    scene.clock.now = NOW + 23 * 3600  # 08:00 the next day: too late for yesterday's
    assert scene.nudges.send_pending() == 0
    assert messages(scene) == []


def test_a_nudge_waits_for_the_persons_week_summary(scene):
    two_bills(scene)
    written(scene)
    scene.conn.execute(
        "INSERT INTO week_summary(person_id, week_start, items, template, state, queued_at) "
        "VALUES ('owner', '2027-01-11', '[]', 't', 'written', ?)",
        (NOW,),
    )
    assert scene.nudges.send_pending() == 0
    scene.conn.execute("UPDATE week_summary SET state = 'sent', sent_at = ?", (NOW,))
    assert scene.nudges.send_pending() == 1


def test_a_line_paid_before_sending_is_left_out(scene):
    _electricity, december, january, _water = two_bills(scene)
    written(scene)
    scene.conn.execute("UPDATE due_period SET state = 'done' WHERE id IN (?, ?)", (december, january))
    scene.nudges.send_pending()
    [(_, text, labels)] = messages(scene)
    assert labels == [scene.locale.text("nudge_paid_alone")]
    assert "electricity" not in text  # the written text named it: Core's template goes instead


def test_a_nudge_whose_lines_are_all_paid_is_not_sent(scene):
    _electricity, december, january, water = two_bills(scene)
    written(scene)
    scene.conn.execute("UPDATE due_period SET state = 'done' WHERE id IN (?, ?)", (december, january))
    matters.set_state(scene.conn, water, "cancelled", NOW)
    assert scene.nudges.send_pending() == 0
    assert messages(scene) == []
    assert scene.conn.execute("SELECT state FROM bill_nudge").fetchone()[0] == "sent"


def test_yesterdays_unsent_nudge_is_dropped(scene):
    two_bills(scene)
    scene.clock.now = NOW + 24 * 3600
    scene.nudges.send_pending()
    assert scene.conn.execute("SELECT state FROM bill_nudge").fetchone()[0] == "dropped"
    assert messages(scene) == []


def pressed(scene, number):
    paid = scene.locale.text("nudge_paid_button").format(text=number)
    payload = json.loads(scene.conn.execute("SELECT payload FROM outbound WHERE method = 'sendMessage'").fetchone()[0])
    token = next(b["callback_data"] for line in payload["reply_markup"]["inline_keyboard"] for b in line
                 if b["text"] == paid)  # fmt: skip
    return scene.conn.execute("SELECT * FROM button_action WHERE id = ?", (button_id(token),)).fetchone()


def test_a_press_closes_exactly_its_lines_rows(scene):
    electricity, december, january, _water = two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    assert scene.nudges.pressed(pressed(scene, 1), "owner") is True
    states = dict(scene.conn.execute("SELECT id, state FROM due_period").fetchall())
    assert (states[december], states[january]) == ("done", "done")
    assert [r for r in states.values() if r == "open"] == ["open"]  # water's stays
    done_by = {r[0] for r in scene.conn.execute("SELECT done_by FROM item_done WHERE item_id = ?", (electricity,))}
    assert done_by == {"owner"}
    assert scene.conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'editMessageReplyMarkup'").fetchone()[0]


def test_a_second_press_closes_nothing(scene):
    two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    button = pressed(scene, 1)
    assert scene.nudges.pressed(button, "owner") is True
    again = scene.conn.execute("SELECT * FROM button_action WHERE id = ?", (button["id"],)).fetchone()
    assert scene.nudges.pressed(again, "owner") is False
    assert scene.conn.execute("SELECT COUNT(*) FROM item_done").fetchone()[0] == 2


def test_another_persons_press_closes_nothing(scene):
    two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    assert scene.nudges.pressed(pressed(scene, 1), "member") is False
    assert scene.conn.execute("SELECT COUNT(*) FROM item_done").fetchone()[0] == 0


def test_a_line_paid_another_way_is_marked(scene):
    _electricity, december, january, _water = two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    scene.conn.execute("UPDATE due_period SET state = 'done' WHERE id IN (?, ?)", (december, january))
    assert scene.nudges.settle_lines() == 1
    button = pressed(scene, 1)
    assert button["used_at"] is not None
    assert scene.conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'editMessageReplyMarkup'").fetchone()[0]
    assert scene.nudges.settle_lines() == 0


def last_keyboard(scene):
    row = scene.conn.execute(
        "SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return [button for line in json.loads(row[0])["reply_markup"]["inline_keyboard"] for button in line]


def test_a_cancelled_bills_button_greys_with_no_tick(scene):
    """#603: it was ticked as paid."""
    electricity, *_ = two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    matters.set_state(scene.conn, electricity, "cancelled", NOW)
    assert scene.nudges.settle_lines() == 1
    [button] = [each for each in last_keyboard(scene) if "disabled" in each]
    assert button["text"].endswith("1")  # electricity, the first of the two
    assert "style" not in button


def test_yesterdays_buttons_grey_once_they_expired(scene):
    """#603: each unpaid morning left a message whose buttons looked alive and said that they no longer work."""
    two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    scene.clock.now += 86400 + 60
    assert scene.nudges.settle_lines() == 2
    assert all("disabled" in each and "style" not in each for each in last_keyboard(scene))
    assert scene.nudges.settle_lines() == 0


def test_a_very_long_template_is_cut_by_whole_bills(scene):
    for number in range(30):
        row(scene, bill(scene, f"pay {number} " + "x" * 300), "2027-01-15")
    scene.nudges.queue(TODAY.isoformat())
    scene.nudges.send_pending()
    text = json.loads(scene.conn.execute("SELECT payload FROM outbound").fetchone()[0])["text"]
    assert len(text) <= 4000
    shown = sum("xxx" in line for line in text.splitlines())
    assert text.splitlines()[-1] == scene.locale.text("summary_more").format(n=30 - shown)


def test_one_bad_row_holds_no_other_step(scene, monkeypatch):
    two_bills(scene)
    written(scene)

    def broken():
        raise RuntimeError("x")

    monkeypatch.setattr(scene.nudges, "send_pending", broken)
    called = []
    monkeypatch.setattr(scene.nudges, "settle_lines", lambda: called.append(1) or 0)
    scene.nudges.tick()
    assert called == [1]
    assert "nudges_failed" in EventLog(scene.conn).kinds()


def test_restore_settles_the_days_nudge(core_db):
    from datetime import datetime

    from klepa_core.restore import _settle_daily_jobs

    cfg, conn, _ = core_db
    _settle_daily_jobs(conn, cfg, ZONE, datetime(2027, 1, 15, 10, 0, tzinfo=ZONE).timestamp())
    assert conn.execute("SELECT last_day FROM job_run WHERE name = 'bill_nudges'").fetchone()[0] == "2027-01-15"


def test_a_stale_week_summary_holds_no_nudge(scene):
    two_bills(scene)
    written(scene)
    scene.conn.execute(
        "INSERT INTO week_summary(person_id, week_start, items, template, state, queued_at) "
        "VALUES ('owner', '2026-12-28', '[]', 't', 'failed', ?)",
        (NOW,),
    )
    assert scene.nudges.send_pending() == 1


# ---- the final review's fixes ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["matter closed", "past its end"])
def test_a_bill_no_longer_kept_after_queueing_is_left_out(scene, how):
    """Review I1: the send reads the same "kept" as the queue."""
    electricity, _december, _january, _water = two_bills(scene)
    written(scene)
    if how == "matter closed":
        matter = matters.new_matter(scene.conn, space_id="shared", title="flat", notes="", created_by="owner", now=NOW)
        scene.conn.execute("UPDATE item SET matter_id = ? WHERE id = ?", (matter, electricity))
        scene.conn.execute("UPDATE matter SET state = 'closed' WHERE id = ?", (matter,))
    else:
        scene.conn.execute("UPDATE item SET end_date = '2026-12-01' WHERE id = ?", (electricity,))
    scene.nudges.send_pending()
    [(_, _, labels)] = messages(scene)
    assert labels == [scene.locale.text("nudge_paid_alone")]


def test_a_partly_paid_bill_gives_way_to_the_template(scene):
    """Review M8: the written text named December; only January is left."""
    _electricity, december, _january, _water = two_bills(scene)
    written(scene)
    scene.conn.execute("UPDATE due_period SET state = 'done' WHERE id = ?", (december,))
    scene.nudges.send_pending()
    [(_, text, _)] = messages(scene)
    assert text.splitlines()[0] == scene.locale.text("nudge_header")
    assert "December" not in text


def test_periods_without_a_name_read_as_days(scene):
    item = bill(scene, "pay gas")
    row(scene, item, "2026-12-28")
    row(scene, item, "2027-01-15")
    scene.nudges.queue(TODAY.isoformat())
    scene.clock.now = NOW + 601
    scene.nudges.send_pending()
    [(_, text, _)] = messages(scene)
    assert "28.12" in text
    assert "2026-12-28" not in text


def test_one_broken_nudge_holds_no_other(scene, monkeypatch):
    """Review M2: each person's nudge goes on its own."""
    two_bills(scene)
    member_bill = bill(scene, "pay phone", space="personal:member", creator="member")
    row(scene, member_bill, "2027-01-15")
    scene.conn.execute("DELETE FROM bill_nudge_line")
    scene.conn.execute("DELETE FROM bill_nudge")
    scene.nudges.queue(TODAY.isoformat())
    scene.conn.execute("UPDATE bill_nudge SET state = 'cancelled'")
    real = scene.nudges._send

    def send(nudge, now):
        if nudge["person_id"] == "owner":
            raise RuntimeError("x")
        return real(nudge, now)

    monkeypatch.setattr(scene.nudges, "_send", send)
    assert scene.nudges.send_pending() == 1
    assert [chat for chat, _, _ in messages(scene)] == [MEMBER]
    assert "nudges_failed" in EventLog(scene.conn).kinds()


def test_a_bill_paid_in_part_gets_no_tick_when_its_button_expires(scene):
    _electricity, december, _january, _water = two_bills(scene)
    written(scene)
    scene.nudges.send_pending()
    confirm(scene)
    scene.conn.execute("UPDATE due_period SET state = 'done' WHERE id = ?", (december,))
    scene.clock.now += 86400 + 60
    assert scene.nudges.settle_lines() == 2
    assert all("style" not in button for button in last_keyboard(scene))
    edits = scene.conn.execute("SELECT COUNT(*) FROM outbound WHERE method = 'editMessageReplyMarkup'").fetchone()[0]
    assert edits == 1  # one for the message, not one per button


@pytest.mark.parametrize(
    ("cycle", "due_on", "end", "reminded"),
    [
        (date(2027, 1, 20), date(2027, 1, 12), "2027-01-13", True),  # the rule's own day is after the end
        (date(2027, 1, 10), date(2027, 1, 12), "2027-01-11", True),  # due after the end: still owed
        (date(2027, 1, 12), date(2027, 1, 12), "2027-01-11", False),  # wholly after it
    ],
)
def test_the_last_bill_before_an_end_is_nudged_until_paid(scene, cycle, due_on, end, reminded):
    """#760"""
    item = bill(scene)
    period = row(scene, item, due_on.isoformat())
    scene.conn.execute("UPDATE due_period SET cycle = ? WHERE id = ?", (cycle.isoformat(), period))
    scene.conn.execute("UPDATE item SET end_date = ? WHERE id = ?", (end, item))
    for today in (date(2027, 1, 10), date(2027, 1, 12), date(2027, 1, 30)):
        due = scene.nudges.due_rows("owner", today)
        assert [each["id"] for each in due.get(item, [])] == ([period] if reminded else [])
