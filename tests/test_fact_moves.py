"""Bills PR 2a: a deadline's fact gets another date, and Core moves its open item and the reminders with it, telling the
item's creator with a "Put back" button (design 2026-12-21-klepa-bills-and-summaries-design.md)."""

import json
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from helpers import item_for
from klepa_core import periods
from klepa_core.events import EventLog
from klepa_core.fact_moves import FactMoves
from klepa_core.recurrence import Rule, occurrences
from klepa_core.reminders import Reminders
from test_tools import NOW, store

ZONE = ZoneInfo("Europe/Berlin")  # NOW is 2027-01-15 09:00 there
QUIET = (time(23), time(8))


@pytest.fixture
def scene(core_db):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from klepa_core.gatekeeper.outbox import Outbox

    events = EventLog(conn)
    outbox = Outbox(conn, None, events, bot="family")
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, QUIET, True, events, clock=lambda: NOW)
    moves = FactMoves(conn, outbox, cfg.locale, members, reminders, events, clock=lambda: NOW)
    first = reminder(conn, "2027-02-09")
    item = item_for(conn, first)
    second = reminder(conn, "2027-02-09")
    conn.execute("UPDATE reminder SET item_id = ? WHERE id = ?", (item, second))
    conn.execute(
        "UPDATE item SET fact_key = 'fact:x', fact_version = 1, on_date = '2027-02-10', text = 'pay tax' WHERE id = ?",
        (item,),
    )
    conn.execute("UPDATE reminder SET days_before = 1")
    return SimpleNamespace(conn=conn, moves=moves, locale=cfg.locale, item=item, owner=members["owner"])


def reminder(conn, start, rule=None, created_by="owner"):
    return conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due) VALUES ('shared', ?, ?, 'pay tax', ?, ?, '09:00', 0, 0, "
        "'active', 1, 1, 1)",
        (created_by, json.dumps([created_by]), (rule or Rule("once")).to_json(), start),
    ).lastrowid


def word(scene, version, day, record=None):
    """The deadline's fact, from a record or from the person's own words."""
    scene.conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, "
        "source_evidence_id, quote, status, derived_under_external, created_by, created_at) VALUES "
        "('fact:x', ?, 'shared', 's', 'date:expiry', ?, ?, ?, 'q', 'extracted', 0, 'owner', 1)",
        (version, day, "message" if record is None else "record", record),
    )


def item(scene):
    return scene.conn.execute("SELECT * FROM item WHERE id = ?", (scene.item,)).fetchone()


def starts(scene):
    rows = scene.conn.execute("SELECT start_date FROM reminder WHERE item_id = ? ORDER BY id", (scene.item,))
    return [row[0] for row in rows]


def sent(scene):
    rows = scene.conn.execute("SELECT idempotency_key, payload FROM outbound ORDER BY id").fetchall()
    return [(str(row[0]), json.loads(row[1])["text"]) for row in rows if json.loads(row[1]).get("text")]


def actions(scene):
    return [str(row[0]) for row in scene.conn.execute("SELECT action FROM button_action ORDER BY rowid")]


def press(scene, person="owner"):
    row = scene.conn.execute("SELECT * FROM button_action WHERE action LIKE 'fact_back:%'").fetchone()
    return scene.moves.back_pressed(row, person)


def test_a_changed_deadline_moves_its_item_and_reminders_and_tells_the_creator(scene):
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20") == 1
    assert (item(scene)["on_date"], item(scene)["fact_version"]) == ("2027-02-20", 2)
    assert starts(scene) == ["2027-02-19", "2027-02-19"]
    text = scene.locale.text("fact_moved").format(text="pay tax", date="20.02.2027")
    assert [line for _, line in sent(scene)] == [text]
    assert actions(scene) == [f"fact_back:{scene.item}:2027-02-10"]


def test_whose_word_a_moved_day_is(scene):
    """#1010: of the paper the new date came from, of the person who gave it, and of the one who put it back."""
    at = "SELECT person_at, paper_at FROM item WHERE id = ?"
    store(scene.conn, "letter", "owner", "letter.pdf", received="2027-01-10T10:00:00Z")
    scene.conn.execute("UPDATE item SET person_at = NULL WHERE id = ?", (scene.item,))
    word(scene, 2, "2027-02-20", record="letter")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert tuple(scene.conn.execute(at, (scene.item,)).fetchone()) == (None, 1799575200)
    button = scene.conn.execute("SELECT * FROM button_action WHERE action LIKE 'fact_back:%'").fetchone()
    assert scene.moves.back_pressed(button, "owner")
    assert scene.conn.execute(at, (scene.item,)).fetchone()[0] == NOW
    scene.conn.execute("UPDATE item SET person_at = NULL WHERE id = ?", (scene.item,))
    word(scene, 3, "2027-02-22")
    scene.moves.changed("fact:x", 2, "fact:x", 3, "2027-02-22")
    assert scene.conn.execute(at, (scene.item,)).fetchone()[0] == NOW


@pytest.mark.parametrize("newer", ["person_at", "paper_at"])
def test_a_paper_read_late_moves_nothing_said_after_it_came(scene, newer):
    """#1010: its date is the fact's newest, and the thing stands on a day a person or a later paper gave since."""
    store(scene.conn, "letter", "owner", "letter.pdf", received="2027-01-10T10:00:00Z")
    scene.conn.execute(f"UPDATE item SET person_at = NULL, {newer} = ? WHERE id = ?", (1799575200 + 60, scene.item))
    before = tuple(item(scene)), starts(scene)
    word(scene, 2, "2027-02-20", record="letter")
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20") == 0
    assert (tuple(item(scene)), starts(scene)) == before
    assert sent(scene) == []
    kept = scene.conn.execute("SELECT data FROM event_log WHERE kind = 'old_paper_left'").fetchall()
    assert [json.loads(row[0]) for row in kept] == [{"item": scene.item, "newer": newer[:-3], "what": ["date"]}]
    word(scene, 3, "2027-02-22")  # a person's own word moves it still
    assert scene.moves.changed("fact:x", 2, "fact:x", 3, "2027-02-22") == 1


def test_the_move_is_told_once(scene):
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert len(sent(scene)) == 1
    assert starts(scene) == ["2027-02-19", "2027-02-19"]


def test_back_puts_it_where_it_was(scene):
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert press(scene)
    assert item(scene)["on_date"] == "2027-02-10"
    assert starts(scene) == ["2027-02-09", "2027-02-09"]
    back = scene.locale.text("fact_moved_back").format(date="10.02.2027")
    assert sent(scene)[-1][1] == back
    assert not press(scene)  # spent


def test_back_by_someone_else_does_nothing(scene):
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert not press(scene, "member")
    assert item(scene)["on_date"] == "2027-02-20"


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_a_done_or_cancelled_item_is_not_moved(scene, state):
    scene.conn.execute("UPDATE item SET state = ? WHERE id = ?", (state, scene.item))
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20") == 0
    assert item(scene)["on_date"] == "2027-02-10"
    assert sent(scene) == []


def test_a_date_in_conflict_with_a_persons_word_moves_nothing(scene):
    """A record that disagrees with what a person said stands beside it in conflict: the person's word holds."""
    conn = scene.conn
    said = conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, quote, status, "
        "created_by, created_at, derived_under_external) VALUES ('fact:x', 1, 'shared', 's', 'date:due', "
        "'2027-02-10', 'message', 'q', 'confirmed', 'owner', 1, 0)"
    ).lastrowid
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, quote, status, "
        "created_by, created_at, derived_under_external, conflict_with) VALUES ('fact:x', 2, 'shared', 's', "
        "'date:due', '2027-02-20', 'record', 'q', 'extracted', 'owner', 1, 0, ?)",
        (said,),
    )
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20") == 0
    assert item(scene)["on_date"] == "2027-02-10"


def test_a_repeating_items_rows_follow(scene):
    conn = scene.conn
    monthly = Rule("monthly", day=10)
    conn.execute("UPDATE reminder SET rule = ?, start_date = '2027-01-09' WHERE item_id = ?",
                 (monthly.to_json(), scene.item))  # fmt: skip
    conn.execute(
        "UPDATE item SET rule = ?, on_date = '2027-01-10', kind = 'due' WHERE id = ?", (monthly.to_json(), scene.item)
    )
    periods.ensure_rows(conn, periods_today(), ZONE, NOW)
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-15") == 1
    days = [row[0] for row in conn.execute("SELECT due_on FROM due_period WHERE state = 'open' ORDER BY due_on")]
    assert "2027-02-15" in days
    assert "2027-02-10" not in days


def periods_today():
    return datetime.fromtimestamp(NOW, ZONE).date()


def monthly_item(scene, day, anchor, start):
    rule = Rule("monthly", day=day)
    scene.conn.execute("UPDATE reminder SET rule = ?, start_date = ? WHERE item_id = ?",
                       (rule.to_json(), start, scene.item))  # fmt: skip
    scene.conn.execute("UPDATE item SET rule = ?, on_date = ?, kind = 'due' WHERE id = ?",
                       (rule.to_json(), anchor, scene.item))  # fmt: skip
    periods.ensure_rows(scene.conn, periods_today(), ZONE, NOW)


def test_a_repeating_item_without_reminders_moves_its_own_rule(scene):
    """Final review I2: a bill (nudged, no reminders of its own) moves its day too, not only its anchor."""
    monthly_item(scene, 10, "2027-01-10", "2027-01-09")
    scene.conn.execute("UPDATE reminder SET state = 'cancelled' WHERE item_id = ?", (scene.item,))
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-15")
    assert Rule.from_json(item(scene)["rule"]) == Rule("monthly", day=15)
    days = [row[0] for row in scene.conn.execute("SELECT due_on FROM due_period WHERE state = 'open'")]
    assert days == ["2027-02-15"]


def test_a_repeat_moved_across_a_month_end_lands_on_the_new_day(scene):
    """Final review I3: the gap between next days never lands on the anchor of a month of another length."""
    monthly_item(scene, 28, "2026-11-28", "2026-11-27")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-03")
    assert Rule.from_json(item(scene)["rule"]) == Rule("monthly", day=3)
    rules = {row[0] for row in scene.conn.execute("SELECT rule FROM reminder WHERE state = 'active'")}
    assert {Rule.from_json(rule) for rule in rules} == {Rule("monthly", day=3)}  # the day; its lead is a day


def fact(scene, value, repeat, version=2):
    scene.conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, repeat, source_kind, quote, "
        "status, created_by, created_at, derived_under_external) VALUES ('fact:x', ?, 'shared', 's', 'date:due', ?, ?, "
        "'message', 'q', 'confirmed', 'owner', 1, 0)",
        (version, value, repeat),
    )


def rules(scene):
    """The item's rule and its active reminders', all of them."""
    rows = scene.conn.execute("SELECT rule FROM reminder WHERE item_id = ? AND state = 'active'", (scene.item,))
    return {Rule.from_json(item(scene)["rule"])} | {Rule.from_json(row[0]) for row in rows}


def repeating_item(scene, rule, anchor, start):
    scene.conn.execute("UPDATE reminder SET rule = ?, start_date = ? WHERE item_id = ?",
                       (rule.to_json(), start, scene.item))  # fmt: skip
    scene.conn.execute("UPDATE item SET rule = ?, on_date = ?, kind = 'due' WHERE id = ?",
                       (rule.to_json(), anchor, scene.item))  # fmt: skip


def test_a_day_a_short_month_lacks_stays_the_repeats_day(scene):
    """#469: the rent moves to the 31st in January's last week: February has it on the 28th, March on the 31st."""
    monthly_item(scene, 5, "2027-01-05", "2027-01-04")
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert rules(scene) == {Rule("monthly", day=31)}
    assert (item(scene)["on_date"], starts(scene)) == ("2027-02-28", ["2027-02-27", "2027-02-27"])


def test_a_leap_day_stays_the_repeats_day(scene):
    """#472: a birthday on 29 February comes on the 28th only in the years without one."""
    repeating_item(scene, Rule("yearly", day=5, month=3), "2027-03-05", "2027-03-04")
    fact(scene, "--02-29", "yearly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert rules(scene) == {Rule("yearly", day=29, month=2)}


def test_a_new_day_that_falls_on_the_same_date_this_month_moves_the_rule(scene):
    """The 28th and the 31st are one date in February: the repeat still takes the new day, and it is told."""
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    monthly_item(scene, 28, "2027-01-28", "2027-01-27")
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert rules(scene) == {Rule("monthly", day=31)}
    assert len(sent(scene)) == 1


def test_an_invoice_on_a_short_months_last_day_leaves_the_repeat(scene):
    """February's invoice of a bill due on the 31st says the 28th: that is its day in February, no new day."""
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    monthly_item(scene, 31, "2027-01-31", "2027-01-30")
    fact(scene, "2027-02-28", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert rules(scene) == {Rule("monthly", day=31)}
    assert item(scene)["fact_version"] == 2
    assert sent(scene) == []


def test_a_repeats_first_full_date_gives_its_day(scene):
    """A repeat known by its first date, 31 January: in February it is the 28th, and its day is still the 31st."""
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    monthly_item(scene, 5, "2027-01-05", "2027-01-04")
    fact(scene, "2027-01-31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert rules(scene) == {Rule("monthly", day=31)}


def test_put_back_keeps_the_day_a_short_month_lacks(scene):
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    monthly_item(scene, 31, "2027-01-31", "2027-01-30")
    fact(scene, "---05", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-05")
    assert rules(scene) == {Rule("monthly", day=5)}
    assert press(scene)
    assert rules(scene) == {Rule("monthly", day=31)}
    assert item(scene)["on_date"] == "2027-02-28"


def test_put_back_keeps_the_day_of_a_repeat_every_few_months(scene):
    """Such a rule has its day from its first date alone: put back on 28 February it must still reach 31 May."""
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    rule = Rule("months", 3)
    repeating_item(scene, rule, "2026-08-31", "2026-08-30")
    fact(scene, "2027-03-10", None)
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-03-10")
    assert press(scene)
    first = date.fromisoformat(item(scene)["on_date"])
    after = datetime(2027, 2, 4, tzinfo=ZONE)
    days = [found.date().isoformat() for found in
            occurrences(rule, first, time(9), ZONE, after, datetime(2027, 6, 30, tzinfo=ZONE))]  # fmt: skip
    assert days == ["2027-02-28", "2027-05-31"]
    assert starts(scene) == [(first - timedelta(days=1)).isoformat()] * 2


def test_put_back_after_a_change_that_shows_the_same_date(scene):
    """The review's I1: 28 to 31 in February and back: the button says it is put back, so it must be."""
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    monthly_item(scene, 28, "2027-01-28", "2027-01-27")
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert press(scene)
    assert rules(scene) == {Rule("monthly", day=28)}


def test_a_change_that_shows_the_same_date_leaves_a_paid_month_paid(scene):
    """The review's 3 and 4: only the days after it are new, and the message names the first of them."""
    scene.moves.clock = scene.moves.reminders.clock = lambda: NOW + 20 * 86400  # 4 February
    monthly_item(scene, 28, "2027-01-28", "2027-01-27")
    scene.conn.execute(
        "INSERT INTO item_done(item_id, occurrence, done_by, done_at) VALUES (?, '2027-02-28', 'owner', 1)",
        (scene.item,),
    )
    periods.ensure_rows(scene.conn, date(2027, 2, 4), ZONE, NOW + 20 * 86400)
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert scene.conn.execute("SELECT occurrence FROM item_done").fetchall()[0][0] == "2027-02-28"
    february = scene.conn.execute("SELECT state FROM due_period WHERE cycle = '2027-02-28'").fetchone()
    assert february[0] == "done"
    told = scene.locale.text("fact_moved").format(text="pay tax", date="31.03.2027")
    assert [line for _, line in sent(scene)] == [told]


def test_a_change_that_shows_the_same_date_moves_the_reminders_after_it(scene):
    """February's reminder came already (a day before): the next is a day before 31 March, not before the 28th."""
    now = datetime(2027, 2, 27, 12, tzinfo=ZONE)
    scene.moves.clock = scene.moves.reminders.clock = now.timestamp
    monthly_item(scene, 28, "2027-01-28", "2027-01-27")
    scene.conn.execute("UPDATE reminder SET fired_until = ?, next_due = ?",
                       (now.timestamp() - 3600, datetime(2027, 3, 27, 9, tzinfo=ZONE).timestamp()))  # fmt: skip
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    due = {row[0] for row in scene.conn.execute("SELECT next_due FROM reminder")}
    assert due == {datetime(2027, 3, 30, 9, tzinfo=ZONE).timestamp()}


def test_a_change_that_shows_the_same_date_keeps_a_reminder_the_night_holds(scene):
    """February's came at 23:30 and waits for the morning: it still comes then, not a month later."""
    now, morning = datetime(2027, 2, 27, 23, 45, tzinfo=ZONE), datetime(2027, 2, 28, 8, tzinfo=ZONE)
    scene.moves.clock = scene.moves.reminders.clock = now.timestamp
    monthly_item(scene, 28, "2027-01-28", "2027-01-27")
    scene.conn.execute("UPDATE reminder SET at_time = '23:30', fired_until = ?, next_due = ?",
                       (datetime(2027, 1, 28, 8, tzinfo=ZONE).timestamp(), morning.timestamp()))  # fmt: skip
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert {row[0] for row in scene.conn.execute("SELECT next_due FROM reminder")} == {morning.timestamp()}
    scene.moves.reminders.clock = lambda: morning.timestamp() + 1
    assert scene.moves.reminders.fire_due() == 2
    assert [row[0] for row in scene.conn.execute("SELECT missed FROM reminder_firing")] == [0, 0]  # none was missed


def test_the_invoice_after_a_short_month_shows_a_real_move(scene):
    """The re-review's 3: February's said the 28th, the 31st's own day there; March's says the 28th: it did move."""
    monthly_item(scene, 31, "2027-01-31", "2027-01-30")
    fact(scene, "2027-02-28", "monthly")
    fact(scene, "2027-03-28", "monthly", version=3)
    scene.conn.execute("UPDATE item SET fact_version = 2 WHERE id = ?", (scene.item,))
    scene.moves.changed("fact:x", 2, "fact:x", 3, "2027-01-28")
    assert rules(scene) == {Rule("monthly", day=28)}


def test_the_invoice_after_a_short_month_leaves_a_day_the_person_chose(scene):
    """Put back on the 25th, or moved there by words: the same day of the month in the next invoice says nothing."""
    monthly_item(scene, 25, "2027-01-25", "2027-01-24")
    fact(scene, "2027-02-28", "monthly")
    fact(scene, "2027-03-28", "monthly", version=3)
    scene.conn.execute("UPDATE item SET fact_version = 2 WHERE id = ?", (scene.item,))
    scene.moves.changed("fact:x", 2, "fact:x", 3, "2027-01-28")
    assert rules(scene) == {Rule("monthly", day=25)}
    assert item(scene)["fact_version"] == 3
    assert sent(scene) == []


def test_an_invoice_read_after_a_short_months_last_day_leaves_the_repeat(scene):
    """The review's 8: February's invoice read in March: its 28th is the 31st's own day in February."""
    scene.moves.clock = scene.moves.reminders.clock = datetime(2027, 3, 1, 9, tzinfo=ZONE).timestamp
    monthly_item(scene, 31, "2027-01-31", "2027-01-30")
    fact(scene, "2027-02-28", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-03-28")
    assert rules(scene) == {Rule("monthly", day=31)}
    assert item(scene)["fact_version"] == 2
    assert sent(scene) == []


def test_an_older_put_back_button_still_works(scene):
    """A button sent before #469 names no day: the date's own is taken."""
    monthly_item(scene, 10, "2027-01-10", "2027-01-09")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-15")
    scene.conn.execute("UPDATE button_action SET action = ?", (f"fact_back:{scene.item}:2027-02-10",))
    assert press(scene)
    assert rules(scene) == {Rule("monthly", day=10)}


def test_a_reminder_that_would_come_after_the_new_day_goes_and_is_told(scene):
    """Final review I4: the deadline came forward past its reminders' time: they go, and the creator hears so."""
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-01-15")
    assert item(scene)["on_date"] == "2027-01-15"
    active = scene.conn.execute("SELECT COUNT(*) FROM reminder WHERE item_id = ? AND state = 'active'", (scene.item,))
    assert active.fetchone()[0] == 0
    told = sent(scene)[-1][1]
    assert scene.locale.text("fact_reminder_dropped") in told


def test_a_moved_item_puts_off_a_reminder_that_waits_for_its_button(scene):
    """#614: the press would set a reminder on the day the item no longer stands on."""
    payload = {"recipients": ["member"], "text": "pay tax", "rule": Rule("once").to_json(), "start": "2027-02-10",
               "at": "09:00", "first": "2027-02-10T09:00:00+01:00", "item": scene.item, "days_before": 0}  # fmt: skip
    reminders = scene.moves.reminders
    reminders.ask("owner", 1, None, payload)
    assert len(reminders.waiting(scene.item)) == 1
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert reminders.waiting(scene.item) == []
    told = [text for key, text in sent(scene) if key.startswith("fact_moved:")]
    assert scene.locale.text("fact_button_off") in told[0]


def confirmed(scene):
    scene.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = id")


def back_buttons(scene):
    return scene.conn.execute("SELECT * FROM button_action WHERE action LIKE 'fact_back:%' ORDER BY rowid").fetchall()


def greyed(scene):
    rows = scene.conn.execute("SELECT payload FROM outbound WHERE method = 'editMessageReplyMarkup' ORDER BY id")
    return [json.loads(row[0])["message_id"] for row in rows]


def test_one_item_that_fails_leaves_the_others_theirs(scene, monkeypatch):
    """#599: the fact is kept by then, so nothing may fail the model's call, nor hold another item."""
    other = item_for(scene.conn, reminder(scene.conn, "2027-02-09"))
    scene.conn.execute(
        "UPDATE item SET fact_key = 'fact:x', fact_version = 1, on_date = '2027-02-10' WHERE id = ?", (other,)
    )
    real = scene.moves._shift

    def shift(row, *rest):
        if int(row["id"]) == scene.item:
            raise RuntimeError("cut")
        return real(row, *rest)

    monkeypatch.setattr(scene.moves, "_shift", shift)
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20") == 1
    days = dict(tuple(row) for row in scene.conn.execute("SELECT id, on_date FROM item").fetchall())
    assert days == {scene.item: "2027-02-10", other: "2027-02-20"}
    assert "fact_move_failed" in EventLog(scene.conn).kinds()


def test_a_newer_move_spends_the_older_put_back(scene):
    """#599: the first message's button put the item on the day before last."""
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    confirmed(scene)
    scene.moves.changed("fact:x", 2, "fact:x", 3, "2027-02-25")
    old, new = back_buttons(scene)
    assert (old["used_at"] is not None, new["used_at"]) == (True, None)
    assert greyed(scene) == [1]
    assert not scene.moves.back_pressed(old, "owner")
    assert item(scene)["on_date"] == "2027-02-25"


def test_put_back_on_an_item_that_is_over_greys_its_button(scene):
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    confirmed(scene)
    scene.conn.execute("UPDATE item SET state = 'done'")
    assert not press(scene)
    assert back_buttons(scene)[0]["used_at"] is not None
    assert greyed(scene) == [1]


def test_put_back_that_failed_can_be_pressed_again(scene, monkeypatch):
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    confirmed(scene)
    with monkeypatch.context() as patch:
        patch.setattr(scene.moves, "_shift", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            press(scene)
    assert back_buttons(scene)[0]["used_at"] is None
    assert press(scene)
    assert item(scene)["on_date"] == "2027-02-10"


# ---- whom else it reminds (#896) -------------------------------------------------------------------------------------
MOVED, BACK = "pay tax: moved to 20.02.2027.", "Put back on 10.02.2027."


def remind(scene, *people, state="active", which=-1):
    ids = [row[0] for row in scene.conn.execute("SELECT id FROM reminder ORDER BY id")]
    scene.conn.execute(
        "UPDATE reminder SET recipients = ?, state = ? WHERE id = ?", (json.dumps(people), state, ids[which])
    )


def at(scene, *when):
    now = datetime(*when, tzinfo=ZONE).timestamp()
    scene.moves.clock = scene.moves.reminders.clock = lambda: now


def to(scene, chat=222222):
    """What went or waits to go to the member: the text, and until when it waits."""
    rows = scene.conn.execute(
        "SELECT payload, next_attempt_at FROM outbound WHERE chat_id = ? AND method = 'sendMessage' "
        "AND state != 'FAILED' ORDER BY id", (chat,),
    )  # fmt: skip
    return [(json.loads(row[0]), row[1]) for row in rows]


@pytest.mark.parametrize("state", ["active", "done"])  # done: it came already, and named the old day
def test_whoever_it_reminds_is_told_too_with_no_button(scene, state):
    remind(scene, "owner", "member", state=state)
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    [(told, waits)] = to(scene)
    assert (told["text"], "reply_markup" in told, waits) == (MOVED, False, None)
    assert len(to(scene, 111111)) == 1


def test_one_it_reminds_no_more_is_not_told(scene):
    remind(scene, "member", state="cancelled")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert to(scene) == []


def test_nor_is_one_who_may_not_see_it(scene):
    matter = scene.conn.execute(
        "INSERT INTO matter(space_id, title, notes, state, created_by, created_at, updated_at) "
        "VALUES ('personal:owner', 'Taxes', '', 'open', 'owner', 1, 1)"
    ).lastrowid
    scene.conn.execute("UPDATE item SET matter_id = ?", (matter,))
    remind(scene, "member", "stranger")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert to(scene) == []


def test_who_pays_a_bill_another_made_is_told(scene):
    """A bill has no reminders of its own; its morning line goes to one person."""
    monthly_item(scene, 10, "2027-01-10", "2027-01-09")
    scene.conn.execute("DELETE FROM reminder")
    scene.conn.execute("UPDATE item SET created_by = 'member', nudge = 1, source = 'document', space_id = 'shared'")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-15")
    [(told, _)] = to(scene, 111111)
    assert (told["text"], "reply_markup" in told) == ("pay tax: moved to 15.02.2027.", False)


def test_a_members_own_bill_is_not_the_owners(scene):
    """Though the owner sees it, in a thing of the family's."""
    matter = scene.conn.execute(
        "INSERT INTO matter(space_id, title, notes, state, created_by, created_at, updated_at) "
        "VALUES ('shared', 'Bills', '', 'open', 'member', 1, 1)"
    ).lastrowid
    scene.conn.execute("DELETE FROM reminder")
    scene.conn.execute("UPDATE item SET created_by = 'member', nudge = 1, source = 'person', matter_id = ?", (matter,))
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert (len(to(scene)), to(scene, 111111)) == (1, [])


def test_they_hear_the_first_day_that_is_new(scene):
    """As the creator does: the 28th and the 31st are one date in February."""
    at(scene, 2027, 2, 4, 9)
    monthly_item(scene, 28, "2027-01-28", "2027-01-27")
    remind(scene, "member")
    fact(scene, "---31", "monthly")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-28")
    assert [told["text"] for told, _ in to(scene)] == ["pay tax: moved to 31.03.2027."]


def test_a_day_that_moved_nothing_is_told_to_nobody(scene):
    remind(scene, "member")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-10")
    assert to(scene) == []


def test_at_night_they_are_told_in_the_morning(scene):
    remind(scene, "member")
    at(scene, 2027, 1, 15, 23, 30)
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    [(_, waits)] = to(scene)
    assert waits == datetime(2027, 1, 16, 8, tzinfo=ZONE).timestamp()


@pytest.mark.parametrize("whose", ["member", "owner"])
def test_they_hear_that_their_own_reminder_went(scene, whose):
    remind(scene, "member", which=0)
    late = ("2027-02-09", "2027-01-15") if whose == "member" else ("2027-01-15", "2027-02-09")
    ids = [row[0] for row in scene.conn.execute("SELECT id FROM reminder ORDER BY id")]
    for one, start in zip(ids, late, strict=True):
        scene.conn.execute("UPDATE reminder SET start_date = ? WHERE id = ?", (start, one))
    real = scene.moves.reminders.move

    def move(person, reminder, start, *rest, **more):
        if reminder == ids[0 if whose == "member" else 1]:
            from klepa_core.reminders import ReminderRefused

            raise ReminderRefused("that time has passed")
        return real(person, reminder, start, *rest, **more)

    scene.moves.reminders.move = move
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-08")
    [(told, _)] = to(scene)
    assert (scene.locale.text("fact_reminder_dropped") in told["text"]) is (whose == "member")


def test_put_back_tells_them_in_answer_to_what_they_were_told(scene):
    remind(scene, "member")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    confirmed(scene)
    at(scene, 2027, 1, 15, 23, 30)
    assert press(scene)
    (_, _), (told, waits) = to(scene)
    theirs = scene.conn.execute("SELECT id FROM outbound WHERE chat_id = 222222 ORDER BY id").fetchone()[0]
    assert (told["text"], told["reply_to"]) == (BACK, theirs)
    assert waits == datetime(2027, 1, 16, 8, tzinfo=ZONE).timestamp()


def test_put_back_before_they_were_told_says_nothing(scene):
    """In the night the button is pressed at once: in the morning nothing has changed for them."""
    remind(scene, "member")
    at(scene, 2027, 1, 15, 23, 30)
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    assert press(scene)
    assert to(scene) == []


def test_put_back_says_nothing_to_one_whose_message_never_arrived(scene):
    remind(scene, "member")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    confirmed(scene)
    scene.conn.execute("UPDATE outbound SET state = 'FAILED', telegram_message_id = NULL WHERE chat_id = 222222")
    assert press(scene)
    assert to(scene) == []


def test_but_not_when_it_took_their_reminder_away(scene, monkeypatch):
    """Of that they hear, with the day the thing has now."""
    remind(scene, "member")
    at(scene, 2027, 1, 15, 23, 30)
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    shift = scene.moves._shift

    def cancels(*args, **more):
        remind(scene, "member", state="cancelled")
        return shift(*args, **more)

    monkeypatch.setattr(scene.moves, "_shift", cancels)
    assert press(scene)
    [(told, _)] = to(scene)
    assert told["text"] == f"pay tax: moved to 10.02.2027.\n{scene.locale.text('fact_reminder_dropped')}"


def test_put_back_tells_one_reminded_since_what_it_is(scene):
    """They were told of no move, so the thing has its name."""
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    remind(scene, "member")
    assert press(scene)
    [(told, _)] = to(scene)
    assert told["text"] == "pay tax: moved to 10.02.2027."


def test_put_back_tells_one_whose_reminder_went(scene):
    remind(scene, "member")
    scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20")
    confirmed(scene)
    remind(scene, "member", state="cancelled")
    assert press(scene)
    assert [told["text"] for told, _ in to(scene)] == [MOVED, BACK]


def test_one_message_that_fails_holds_nothing_back(scene, monkeypatch):
    """The thing has moved and its maker is told: the fact is bound to its new version all the same."""
    remind(scene, "member")
    monkeypatch.setattr(scene.moves, "_others", lambda *_: 1 / 0)
    assert scene.moves.changed("fact:x", 1, "fact:x", 2, "2027-02-20") == 1
    assert (item(scene)["on_date"], item(scene)["fact_version"]) == ("2027-02-20", 2)
    assert len(to(scene, 111111)) == 1
    assert press(scene)
    assert item(scene)["on_date"] == "2027-02-10"
