"""Bills PR 2b: a nudged bill reminds its one person two days before its due day and every morning from it until paid,
all of a person's bills of a morning in one message with a button per bill (design
2026-12-21-klepa-bills-and-summaries-design.md, R2.6, R3.4, R4.5, R5.1)."""

import json
from datetime import date, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters, periods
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
