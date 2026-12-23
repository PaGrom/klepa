"""Due periods (bills and summaries, PR 1): one row per rule cycle of a repeating due item, kept for 35 days ahead;
for an item not nudged a row only mirrors its done (design of 2026-12-21, R4.1, R5.1-R5.4)."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters, periods
from klepa_core.recurrence import Rule

ZONE = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 21, 9, tzinfo=ZONE).timestamp()


@pytest.fixture
def conn(core_db):
    return core_db[1]


def monthly_due(conn, *, day, on, kind="due", state="open", end=None, matter_state=None, created=date(2026, 12, 1)):
    stamp = datetime(created.year, created.month, created.day, 9, tzinfo=ZONE).timestamp()
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="pay rent", on_date=on,
                            rule=Rule("monthly", day=day), todo=True, kind=kind, now=stamp)  # fmt: skip
    if end is not None:
        matters.update_item(conn, item, stamp, end_date=end.isoformat())
    if matter_state is not None:
        matter = matters.new_matter(conn, space_id="shared", title="the flat", notes="", created_by="owner", now=stamp)
        matters.update_item(conn, item, stamp, matter_id=matter)
        matters.update_matter(conn, matter, state=matter_state, now=stamp)
    if state != "open":
        matters.set_state(conn, item, state, stamp)
    return item


def rows(conn, item):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT cycle, due_on, state, made_by FROM due_period WHERE item_id = ? ORDER BY cycle", (item,)
        )
    ]


def test_cycles_of_a_31st_rule_are_the_rules_own_days():
    """The 31st, or a shorter month's last day (#591), as its reminders come (test_recurrence)."""
    rule = Rule("monthly", day=31)
    assert periods.cycle_for(rule, date(2027, 1, 31), date(2027, 2, 27), ZONE) == date(2027, 2, 28)
    assert periods.cycle_for(rule, date(2027, 1, 31), date(2027, 3, 2), ZONE) == date(2027, 2, 28)


def test_ensure_rows_makes_the_next_35_days_once(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    assert periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW) == 1  # 12-28 only; 01-28 is day 38
    assert periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW) == 0
    assert periods.ensure_rows(conn, date(2026, 12, 25), ZONE, NOW) == 1  # 01-28 is now within 35 days
    assert rows(conn, item) == [
        ("2026-12-28", "2026-12-28", "open", "rule"),
        ("2027-01-28", "2027-01-28", "open", "rule"),
    ]


def test_a_cycle_done_before_its_row_is_born_done(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    matters.close(conn, item, "2026-12-28", "owner", NOW)
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    assert rows(conn, item) == [("2026-12-28", "2026-12-28", "done", "rule")]


def test_done_and_reopen_mirror_into_the_row(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    matters.close(conn, item, "2026-12-28", "owner", NOW)
    assert rows(conn, item)[0][2] == "done"
    matters.reopen(conn, item, "2026-12-28", NOW)
    assert rows(conn, item)[0][2] == "open"


def test_rows_follow_drop_and_undo(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    matters.set_state(conn, item, "cancelled", NOW)
    assert rows(conn, item)[0][2] == "dropped"
    matters.set_state(conn, item, "open", NOW)
    assert rows(conn, item)[0][2] == "open"


def test_ensure_rows_skips_what_is_over(conn):
    cancelled = monthly_due(conn, day=28, on=date(2026, 12, 28), state="cancelled")
    ended = monthly_due(conn, day=28, on=date(2026, 10, 28), end=date(2026, 11, 30))
    closed = monthly_due(conn, day=28, on=date(2026, 12, 28), matter_state="closed")
    event = monthly_due(conn, day=28, on=date(2026, 12, 28), kind="event")
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    assert all(rows(conn, item) == [] for item in (cancelled, ended, closed, event))


def test_a_moved_rule_keeps_old_rows_and_adds_none_beside_them(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    matters.update_item(conn, item, NOW, on_date="2026-12-25", rule=Rule("monthly", day=25).to_json())
    periods.ensure_rows(conn, date(2026, 12, 22), ZONE, NOW)
    # 12-25 is within half a gap of the 12-28 row: none beside it; January follows the new day
    assert [row[0] for row in rows(conn, item)] == ["2026-12-28", "2027-01-25"]


def test_an_unmarked_older_cycle_lapses_for_a_plain_item(conn):
    item = monthly_due(conn, day=28, on=date(2026, 11, 28), created=date(2026, 11, 1))
    periods.ensure_rows(conn, date(2026, 11, 21), ZONE, NOW)
    periods.ensure_rows(conn, date(2026, 12, 28), ZONE, NOW)
    assert [(row[0], row[2]) for row in rows(conn, item)][:2] == [("2026-11-28", "lapsed"), ("2026-12-28", "open")]


def test_nearest_row_finds_a_row_within_half_a_gap_only(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    assert periods.nearest_row(conn, item, date(2027, 1, 2), ZONE)["cycle"] == "2026-12-28"
    assert periods.nearest_row(conn, item, date(2027, 1, 20), ZONE) is None


def test_the_keeper_keeps_rows_for_its_clocks_day(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    keeper = periods.Keeper(conn, ZONE, clock=lambda: NOW)
    assert keeper.run_now() == 1
    import asyncio

    asyncio.run(keeper.daily("2026-12-21"))
    assert rows(conn, item) == [("2026-12-28", "2026-12-28", "open", "rule")]


def test_a_move_takes_the_rules_rows_ahead_and_keeps_the_rest(conn):
    item = monthly_due(conn, day=28, on=date(2026, 11, 28), created=date(2026, 11, 1))
    periods.ensure_rows(conn, date(2026, 11, 21), ZONE, NOW)  # 11-28 (open, past by then)
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)  # 12-28 (ahead)
    filed = periods.add_row(conn, item, date(2027, 1, 28), date(2027, 1, 26), "January", "filing", NOW)
    matters.update_item(conn, item, NOW, on_date="2027-01-05", rule=Rule("monthly", day=5).to_json())
    periods.reanchored(conn, item, date(2026, 12, 21), ZONE, NOW)
    cycles = [row[0] for row in rows(conn, item)]
    assert "2026-12-28" not in cycles  # the old rule's day ahead, made by the rule: gone
    assert {"2026-11-28", "2027-01-28"} <= set(cycles)  # the past one and the one a bill set stay
    assert filed in [row[0] for row in conn.execute("SELECT id FROM due_period")]


def test_a_nudged_bills_rows_survive_a_move(conn):
    """Review I1: a bill's rows keep their days when its rule moves (R3.1, R5.3); only a plain item's mirror goes."""
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    conn.execute("UPDATE item SET nudge = 1 WHERE id = ?", (item,))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    matters.update_item(conn, item, NOW, on_date="2027-02-25", rule=Rule("monthly", day=25).to_json())
    periods.reanchored(conn, item, date(2026, 12, 21), ZONE, NOW)
    assert ("2026-12-28", "2026-12-28", "open", "rule") in rows(conn, item)


def test_no_row_past_the_items_end(conn):
    """Review I2: the cycles stop at the item's last day."""
    item = monthly_due(conn, day=28, on=date(2026, 12, 28), end=date(2026, 12, 31))
    periods.ensure_rows(conn, date(2026, 12, 25), ZONE, NOW)
    assert [row[0] for row in rows(conn, item)] == ["2026-12-28"]


def test_an_ended_plain_items_open_row_lapses(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28), end=date(2026, 12, 31))
    periods.ensure_rows(conn, date(2026, 12, 25), ZONE, NOW)
    periods.ensure_rows(conn, date(2027, 1, 2), ZONE, NOW)
    assert rows(conn, item) == [("2026-12-28", "2026-12-28", "lapsed", "rule")]


def test_rows_ahead_go_when_an_item_is_no_longer_due_and_come_back(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    matters.update_item(conn, item, NOW, kind="event")
    periods.ensure_rows(conn, date(2026, 12, 22), ZONE, NOW)
    assert rows(conn, item)[0][2] == "dropped"
    matters.update_item(conn, item, NOW, kind="due")
    periods.ensure_rows(conn, date(2026, 12, 22), ZONE, NOW)
    assert rows(conn, item)[0][2] == "open"


def test_rows_ahead_go_with_a_closed_thing(conn):
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    matter = matters.new_matter(conn, space_id="shared", title="the flat", notes="", created_by="owner", now=NOW)
    matters.update_item(conn, item, NOW, matter_id=matter)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2026, 12, 22), ZONE, NOW)
    assert rows(conn, item)[0][2] == "dropped"


def test_one_broken_rule_stops_no_other_item(conn):
    broken = monthly_due(conn, day=28, on=date(2026, 12, 28))
    conn.execute('UPDATE item SET rule = \'{"kind": "nonsense"}\' WHERE id = ?', (broken,))
    item = monthly_due(conn, day=27, on=date(2026, 12, 27))
    assert periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW) == 1
    assert [row[0] for row in rows(conn, item)] == ["2026-12-27"]


def test_ensure_rows_in_runs_inside_a_transaction(conn):
    """#593.3: a caller's own transaction may hold the rows' work (a filing turn's tool, a plan)."""
    from klepa_core.db import transaction

    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    with transaction(conn):
        assert periods.ensure_rows_in(conn, date(2026, 12, 21), ZONE, NOW, periods.HORIZON_DAYS) == 1
        periods.reanchored_in(conn, item, date(2026, 12, 21), ZONE, NOW)
    assert [row[0] for row in rows(conn, item)] == ["2026-12-28"]


def test_ensure_rows_matches_on_cycle_not_on_a_moved_due_on(conn):
    """#593.6: December's bill came due on 01-14; January's row of the 28th still comes."""
    item = monthly_due(conn, day=28, on=date(2026, 12, 28))
    periods.ensure_rows(conn, date(2026, 12, 21), ZONE, NOW)
    conn.execute("UPDATE due_period SET due_on = '2027-01-14' WHERE item_id = ?", (item,))
    periods.ensure_rows(conn, date(2026, 12, 25), ZONE, NOW)
    assert [row[:2] for row in rows(conn, item)] == [("2026-12-28", "2027-01-14"), ("2027-01-28", "2027-01-28")]


# ---- a second bill in one month (#750) ------------------------------------------------------------------------------

TODAY = date(2026, 12, 21)


def with_extra(conn, extra, *, paid=("first",)):
    """A bill of the 10th whose January has a second one due on `extra`: (item, the extra's row)."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    status, row = periods.place_period(conn, item, extra, None, ZONE, NOW, new=True)
    assert status == "added"
    cycle = conn.execute("SELECT cycle FROM due_period WHERE id = ?", (row,)).fetchone()[0]
    for each, day in (("first", "2027-01-10"), ("extra", cycle)):
        if each in paid:
            matters.close(conn, item, day, "owner", NOW)
    return item, row


@pytest.mark.parametrize("day", [10, 12, 25, 5, 24, 26])
@pytest.mark.parametrize("paid", [("first",), ("first", "extra")])
def test_an_extra_bill_takes_no_other_months_place(conn, day, paid):
    """It took February's: that month's own bill was answered "paid" and never reminded of."""
    item, extra = with_extra(conn, date(2027, 1, day), paid=paid)
    before = [row for row in rows(conn, item) if row[0] < "2027-02-01"]
    assert len(before) == 2
    assert f"2027-01-{day:02}" in {row[1] for row in before}
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    assert ("2027-02-10", "2027-02-10", "open", "rule") in rows(conn, item)
    status, row = periods.place_period(conn, item, date(2027, 2, 9), "February", ZONE, NOW, new=False)
    assert status == "adopted"
    assert row != extra
    assert ("2027-02-10", "2027-02-09", "open", "filing") in rows(conn, item)
    assert conn.execute("SELECT due_on FROM due_period WHERE id = ?", (extra,)).fetchone()[0] == f"2027-01-{day:02}"


def test_the_next_months_paper_before_its_row_is_no_extra_bills(conn):
    """The row of February is made 35 days ahead; its paper may come before, close to the extra one's day."""
    item, extra = with_extra(conn, date(2027, 1, 25), paid=("first", "extra"))
    status, row = periods.place_period(conn, item, date(2027, 2, 5), None, ZONE, NOW, new=False)
    assert status == "added"
    assert row != extra
    assert ("2027-02-10", "2027-02-05", "open", "filing") in rows(conn, item)


def test_the_extra_bills_own_paper_again_is_known(conn):
    item, extra = with_extra(conn, date(2027, 1, 22), paid=("first", "extra"))
    assert periods.place_period(conn, item, date(2027, 1, 22), None, ZONE, NOW, new=False) == ("paid", extra)
    assert len(rows(conn, item)) == 2


def test_a_third_bill_of_the_same_day_has_a_place_too(conn):
    item, _ = with_extra(conn, date(2027, 1, 12))
    assert periods.place_period(conn, item, date(2027, 1, 12), None, ZONE, NOW, new=True)[0] == "added"
    assert [row[1] for row in rows(conn, item)].count("2027-01-12") == 2
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    assert ("2027-02-10", "2027-02-10", "open", "rule") in rows(conn, item)


def test_an_extra_one_of_a_plain_item_lapses_nothing_and_lapses_with_its_month(conn):
    item, _ = with_extra(conn, date(2027, 1, 12), paid=())
    matters.update_item(conn, item, NOW, nudge=0)
    periods.ensure_rows(conn, date(2027, 1, 13), ZONE, NOW)
    assert [row[2] for row in rows(conn, item)] == ["open", "open", "open"]  # two of January and February's
    periods.ensure_rows(conn, date(2027, 2, 10), ZONE, NOW)
    assert [row[2] for row in rows(conn, item)][:3] == ["lapsed", "lapsed", "open"]


def test_an_extra_one_of_an_item_of_every_day_goes_to_the_next_free_day(conn):
    """No day between is free there; it is as before."""
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="pills", on_date=TODAY,
                            rule=Rule("daily"), todo=True, kind="due", now=NOW)  # fmt: skip
    periods.ensure_rows(conn, TODAY, ZONE, NOW, horizon=2)
    assert periods.place_period(conn, item, TODAY, None, ZONE, NOW, new=True)[0] == "added"
    assert [row[:2] for row in rows(conn, item)][-1] == ("2026-12-24", "2026-12-21")


@pytest.mark.parametrize("due", [26, 22])
@pytest.mark.parametrize("again", [0, -1])
def test_the_extra_bills_paper_with_its_day_or_one_near_is_the_extra_ones(conn, due, again):
    """The 26th is nearer to February's day: only the very day finds it there."""
    item, extra = with_extra(conn, date(2027, 1, due), paid=("first", "extra"))
    assert periods.place_period(conn, item, date(2027, 1, due + again), None, ZONE, NOW, new=False) == ("paid", extra)


def test_the_next_months_paper_near_the_extra_ones_day_is_the_next_months(conn):
    item, extra = with_extra(conn, date(2027, 1, 26), paid=("first", "extra"))
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    status, row = periods.place_period(conn, item, date(2027, 1, 28), None, ZONE, NOW, new=False)
    assert status == "adopted"
    assert row != extra
    assert ("2027-02-10", "2027-01-28", "open", "filing") in rows(conn, item)


def test_an_extra_bill_right_between_two_months_hides_neither(conn):
    """28 days from 02-10 to 03-10: the 24th is half a gap from both."""
    item = monthly_due(conn, day=10, on=date(2027, 2, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, date(2027, 2, 1), ZONE, NOW, horizon=10)
    assert periods.place_period(conn, item, date(2027, 2, 24), None, ZONE, NOW, new=True)[0] == "added"
    periods.ensure_rows(conn, date(2027, 2, 20), ZONE, NOW)
    assert [row[0] for row in rows(conn, item)] == ["2027-02-10", "2027-02-24", "2027-03-10"]


@pytest.mark.parametrize(
    ("due", "new", "first", "cycle"),
    [
        (date(2027, 2, 7), True, True, "2027-02-10"),  # near February's day
        (date(2027, 1, 27), False, True, "2027-02-10"),  # not said to be another one
        (date(2027, 1, 27), True, False, "2027-02-10"),  # January has none it could be second to
        (date(2027, 1, 27), True, True, "2027-01-25"),  # January's second one
    ],
)
def test_whose_month_a_new_bill_between_two_is(conn, due, new, first, cycle):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    if first:
        periods.ensure_rows(conn, TODAY, ZONE, NOW)
    assert periods.place_period(conn, item, due, None, ZONE, NOW, new=new)[0] == "added"
    assert cycle in {row[0] for row in rows(conn, item)}


def test_many_extra_ones_of_one_week_leave_the_next_week_its_own(conn):
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="the cleaner", on_date=date(2027, 1, 4),
                            rule=Rule("weekly", weekdays=(0,)), todo=True, kind="due", now=NOW)  # fmt: skip
    periods.ensure_rows(conn, date(2027, 1, 4), ZONE, NOW, horizon=0)
    for _ in range(3):
        assert periods.place_period(conn, item, date(2027, 1, 9), None, ZONE, NOW, new=True)[0] == "added"
    assert [row[0] for row in rows(conn, item)] == ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07"]


def second(conn, item):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT cycle, due_on, state FROM due_period WHERE item_id = ? AND extra ORDER BY cycle", (item,)
        )
    ]


def test_a_second_bill_dropped_with_its_thing_comes_back_with_it(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10), matter_state="open")
    matters.update_item(conn, item, NOW, nudge=1)
    [matter] = conn.execute("SELECT matter_id FROM item WHERE id = ?", (item,)).fetchone()
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    periods.place_period(conn, item, date(2027, 1, 12), None, ZONE, NOW, new=True)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    assert {row[2] for row in rows(conn, item)} == {"dropped"}
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    assert [row[:3] for row in rows(conn, item)] == [
        ("2027-01-10", "2027-01-10", "open"),
        ("2027-01-12", "2027-01-12", "open"),
    ]


def test_a_second_bill_goes_past_the_items_end_and_comes_back_with_a_later_one(conn):
    """By its due day: its cycle, a day beside, may be past the end when the bill is due on the last day."""
    item, _ = with_extra(conn, date(2027, 1, 10), paid=())
    for end, state in (("2027-01-10", "open"), ("2027-01-09", "dropped"), ("2027-01-10", "open")):
        matters.update_item(conn, item, NOW, end_date=end)
        periods.ensure_rows(conn, TODAY, ZONE, NOW)
        assert second(conn, item) == [("2027-01-11", "2027-01-10", state)]
    matters.update_item(conn, item, NOW, end_date="2027-01-09")
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    matters.update_item(conn, item, NOW, end_date=None)
    periods.ensure_rows(conn, date(2027, 1, 12), ZONE, NOW)  # its day has passed meanwhile, as any row's
    assert second(conn, item) == [("2027-01-11", "2027-01-10", "dropped")]


def moved(conn, item, day, on, today):
    matters.update_item(conn, item, NOW, rule=Rule("monthly", day=day).to_json(), on_date=on.isoformat())
    periods.reanchored(conn, item, today, ZONE, NOW)


def test_a_moved_rules_old_row_is_no_second_bill(conn):
    """February's row of the old day stands beside the new day's: its paper is still its own, not one more bill."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, date(2027, 1, 8), ZONE, NOW)
    matters.close(conn, item, "2027-01-10", "owner", NOW)
    moved(conn, item, 25, date(2027, 1, 25), date(2027, 1, 20))
    before = len(rows(conn, item))
    assert periods.place_period(conn, item, date(2027, 2, 9), None, ZONE, NOW, new=False)[0] == "adopted"
    assert len(rows(conn, item)) == before
    assert ("2027-02-10", "2027-02-09", "open", "filing") in rows(conn, item)


def test_a_paid_second_bill_hides_no_month_of_a_moved_rule(conn):
    item, _ = with_extra(conn, date(2027, 1, 25), paid=("first", "extra"))
    moved(conn, item, 1, date(2027, 2, 1), date(2027, 1, 26))
    assert ("2027-02-01", "2027-02-01", "open", "rule") in rows(conn, item)
    assert periods.place_period(conn, item, date(2027, 2, 1), None, ZONE, NOW, new=False)[0] == "adopted"


@pytest.mark.parametrize("paid", [(), ("first", "extra")])
def test_a_rule_moved_onto_a_second_bills_day_sets_it_aside(conn, paid):
    item, _ = with_extra(conn, date(2027, 1, 25), paid=paid)
    moved(conn, item, 25, date(2027, 1, 25), date(2027, 1, 20))
    [(cycle, due_on, state)] = second(conn, item)
    assert (cycle, due_on, state) == ("2027-01-26", "2027-01-25", "done" if paid else "open")
    assert (matters.done_row(conn, item, cycle) is not None) == bool(paid)
    assert matters.done_row(conn, item, "2027-01-25") is None
    periods.ensure_rows(conn, date(2027, 2, 1), ZONE, NOW)
    assert ("2027-02-25", "2027-02-25", "open", "rule") in rows(conn, item)


def test_one_row_half_a_gap_from_two_days_stands_for_one(conn):
    item = monthly_due(conn, day=24, on=date(2027, 2, 24))
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, date(2027, 2, 1), ZONE, NOW)
    moved(conn, item, 10, date(2027, 2, 10), date(2027, 2, 5))
    assert [row[0] for row in rows(conn, item)] == ["2027-02-24", "2027-03-10"]


def test_a_second_bill_beside_a_day_ahead_lapses_no_earlier_one(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    periods.ensure_rows(conn, date(2027, 1, 10), ZONE, NOW)
    periods.place_period(conn, item, date(2027, 2, 5), None, ZONE, NOW, new=True)
    periods.ensure_rows(conn, date(2027, 2, 6), ZONE, NOW)
    assert rows(conn, item)[0][:3] == ("2027-01-10", "2027-01-10", "open")


def test_a_second_bill_of_a_month_done_with_no_row_is_not_born_paid(conn):
    item = monthly_due(conn, day=10, on=date(2026, 12, 10))
    matters.close(conn, item, "2026-12-10", "owner", NOW)
    assert periods.place_period(conn, item, date(2026, 12, 12), None, ZONE, NOW, new=True)[0] == "added"
    assert second(conn, item) == [("2026-12-12", "2026-12-12", "open")]


def test_a_second_bill_of_a_rule_of_two_days_running_takes_a_day_outside_them(conn):
    item = matters.new_item(conn, space_id="shared", created_by="owner", text="the bins", on_date=date(2027, 1, 4),
                            rule=Rule("weekly", weekdays=(0, 1)), todo=True, kind="due", now=NOW)  # fmt: skip
    periods.ensure_rows(conn, date(2027, 1, 4), ZONE, NOW, horizon=7)
    periods.place_period(conn, item, date(2027, 1, 11), None, ZONE, NOW, new=True)
    assert second(conn, item) == [("2027-01-10", "2027-01-11", "open")]
    periods.ensure_rows(conn, date(2027, 1, 5), ZONE, NOW, horizon=7)
    assert ("2027-01-12", "2027-01-12", "open", "rule") in rows(conn, item)


def from_before(conn, item, *days):
    """Rows as a Klepa before the mark made them: (cycle, due day)."""
    for cycle, due_on in days:
        periods.add_row(conn, item, cycle, due_on, None, "filing" if cycle != due_on else "rule", NOW)
    conn.execute("UPDATE due_period SET extra = NULL WHERE item_id = ?", (item,))


@pytest.mark.parametrize("state", ["open", "done"])
def test_a_second_bill_an_older_klepa_made_gives_the_next_month_its_place_back(conn, state):
    """It took the next month's cycle, and has no mark."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    from_before(conn, item, (date(2027, 2, 10), date(2027, 1, 12)))
    old = conn.execute("SELECT id FROM due_period WHERE cycle = '2027-02-10'").fetchone()[0]
    if state == "done":
        matters.close(conn, item, "2027-02-10", "owner", NOW)
    periods.ensure_rows(conn, date(2027, 1, 13), ZONE, NOW)
    assert second(conn, item) == [("2027-01-12", "2027-01-12", state)]
    assert conn.execute("SELECT id FROM due_period WHERE extra").fetchone()[0] == old
    assert ("2027-02-10", "2027-02-10", "open", "rule") in rows(conn, item)
    assert (matters.done_row(conn, item, "2027-01-12") is not None) == (state == "done")
    assert matters.done_row(conn, item, "2027-02-10") is None


def test_an_older_row_due_before_its_month_with_no_earlier_one_stays(conn):
    """January has no row this could be second to: it is February's, due early."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    from_before(conn, item, (date(2027, 2, 10), date(2027, 1, 12)))
    periods.ensure_rows(conn, date(2027, 1, 13), ZONE, NOW)
    assert rows(conn, item) == [("2027-02-10", "2027-01-12", "open", "filing")]
    assert second(conn, item) == []


@pytest.mark.parametrize(
    ("cycle", "due_on"),
    [
        (date(2027, 2, 10), date(2027, 2, 3)),  # its own month's
        (date(2027, 1, 10), date(2027, 2, 9)),  # moved late: a January bill still
    ],
)
def test_an_older_row_that_is_no_second_bill_stays(conn, cycle, due_on):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    periods.ensure_rows(conn, date(2027, 1, 9), ZONE, NOW, horizon=33)
    conn.execute(
        "UPDATE due_period SET due_on = ?, made_by = 'filing', extra = NULL WHERE cycle = ?",
        (due_on.isoformat(), cycle.isoformat()),
    )
    periods.ensure_rows(conn, date(2027, 1, 9), ZONE, NOW)
    assert second(conn, item) == []
    assert (cycle.isoformat(), due_on.isoformat(), "open", "filing") in rows(conn, item)


def test_an_older_second_bill_goes_to_no_day_something_was_done_on(conn):
    """Its mark could not go there, and the day's own would be taken for it."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    from_before(conn, item, (date(2027, 2, 10), date(2027, 1, 12)))
    for day in ("2027-02-10", "2027-01-12"):
        matters.close(conn, item, day, "owner", NOW)
    periods.ensure_rows(conn, date(2027, 1, 13), ZONE, NOW)
    assert second(conn, item) == [("2027-01-11", "2027-01-12", "done")]


def test_a_second_bill_far_before_its_month_is_nearer_to_no_other(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    periods.add_row(conn, item, date(2027, 2, 10), date(2027, 2, 10), None, "rule", NOW)
    periods.place_period(conn, item, date(2027, 1, 24), None, ZONE, NOW, new=True)
    assert second(conn, item) == [("2027-01-26", "2027-01-24", "open")]


def test_a_second_bill_due_on_the_items_last_day_still_waits_after_it(conn):
    """Its cycle is the day after the end. A bill reminds until paid."""
    item, _ = with_extra(conn, date(2027, 1, 10), paid=("first",))
    matters.update_item(conn, item, NOW, end_date="2027-01-10")
    periods.ensure_rows(conn, date(2027, 1, 12), ZONE, NOW)
    assert second(conn, item) == [("2027-01-11", "2027-01-10", "open")]


def test_a_dropped_row_of_an_old_rule_stays_dropped(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    row = periods.add_row(conn, item, date(2027, 1, 20), date(2027, 1, 20), None, "rule", NOW)
    conn.execute("UPDATE due_period SET state = 'dropped' WHERE id = ?", (row,))
    periods.ensure_rows(conn, date(2027, 1, 9), ZONE, NOW)
    assert ("2027-01-20", "2027-01-20", "dropped", "rule") in rows(conn, item)


def test_a_later_months_own_bill_an_older_klepa_put_one_further_gets_its_place_back(conn):
    """January's second one took February's place, so February's own took March's."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    from_before(conn, item, (date(2027, 1, 10), date(2027, 1, 10)), (date(2027, 2, 10), date(2027, 1, 12)),
                (date(2027, 3, 10), date(2027, 2, 9)))  # fmt: skip
    for day in ("2027-01-10", "2027-02-10", "2027-03-10"):
        matters.close(conn, item, day, "owner", NOW)
    periods.ensure_rows(conn, date(2027, 2, 3), ZONE, NOW)
    assert [row[:3] for row in rows(conn, item)] == [
        ("2027-01-10", "2027-01-10", "done"),
        ("2027-01-12", "2027-01-12", "done"),
        ("2027-02-10", "2027-02-09", "done"),
        ("2027-03-10", "2027-03-10", "open"),
    ]
    assert second(conn, item) == [("2027-01-12", "2027-01-12", "done")]


def test_a_bill_whose_day_is_corrected_twice_stays_its_months(conn):
    """Only a row from before the mark is judged by its days."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    periods.ensure_rows(conn, date(2027, 1, 8), ZONE, NOW)
    matters.close(conn, item, "2027-01-10", "owner", NOW)
    for due_on in (date(2027, 2, 5), date(2027, 1, 25)):
        assert periods.place_period(conn, item, due_on, None, ZONE, NOW, new=False)[0] == "adopted"
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    assert [row[:3] for row in rows(conn, item)] == [
        ("2027-01-10", "2027-01-10", "done"),
        ("2027-02-10", "2027-01-25", "open"),
    ]


def february(conn, *, nudge=1, extras=1):
    """A bill of the 10th with its February row and second ones due the same day: (item, its thing)."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10), matter_state="open")
    matters.update_item(conn, item, NOW, nudge=nudge)
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    for _ in range(extras):
        periods.place_period(conn, item, date(2027, 2, 10), None, ZONE, NOW, new=True)
    return item, conn.execute("SELECT matter_id FROM item WHERE id = ?", (item,)).fetchone()[0]


@pytest.mark.parametrize("paid", [False, True])
def test_a_second_bill_due_today_comes_back_with_its_thing(conn, paid):
    """Its cycle may be the day before. Paid while it was away (a question's "yes"), it comes back paid."""
    item, matter = february(conn)
    assert second(conn, item) == [("2027-02-09", "2027-02-10", "open")]
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 1), ZONE, NOW)
    assert second(conn, item) == [("2027-02-09", "2027-02-10", "dropped")]
    if paid:
        matters.close(conn, item, "2027-02-09", "owner", NOW)
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 10), ZONE, NOW)
    assert second(conn, item) == [("2027-02-09", "2027-02-10", "done" if paid else "open")]


def test_second_bills_of_the_items_last_day_wait_after_it(conn):
    """Several: one has a cycle two days after the end, still ahead of the day after it."""
    item, _ = february(conn, extras=4)
    assert [row[0] for row in second(conn, item)] == ["2027-02-08", "2027-02-09", "2027-02-11", "2027-02-12"]
    matters.update_item(conn, item, NOW, end_date="2027-02-10")
    periods.ensure_rows(conn, date(2027, 2, 11), ZONE, NOW)
    assert {row[2] for row in second(conn, item)} == {"open"}


def test_a_plain_items_second_one_waits_as_long_as_its_months_own(conn):
    item, _ = february(conn, nudge=0)
    periods.ensure_rows(conn, date(2027, 2, 10), ZONE, NOW)
    assert second(conn, item) == [("2027-02-09", "2027-02-10", "open")]
    periods.ensure_rows(conn, date(2027, 3, 10), ZONE, NOW)
    assert second(conn, item) == [("2027-02-09", "2027-02-10", "lapsed")]


def test_a_plain_ended_items_second_one_due_today_waits_today(conn):
    item, matter = february(conn, nudge=0)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 9), ZONE, NOW)
    assert second(conn, item) == [("2027-02-09", "2027-02-10", "dropped")]  # ahead still, by its due day


def test_a_paper_that_comes_while_its_months_row_is_dropped_makes_no_second_bill(conn):
    item, matter = february(conn, extras=0)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    assert periods.place_period(conn, item, date(2027, 2, 8), "February", ZONE, NOW, new=False)[0] == "adopted"
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 22), ZONE, NOW)
    assert rows(conn, item) == [("2027-02-10", "2027-02-08", "open", "filing")]


def test_a_paper_of_a_dropped_row_paid_meanwhile_says_paid(conn):
    item, matter = february(conn, extras=0)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    matters.close(conn, item, "2027-02-10", "owner", NOW)
    assert periods.place_period(conn, item, date(2027, 2, 8), None, ZONE, NOW, new=False)[0] == "paid"
    assert rows(conn, item) == [("2027-02-10", "2027-02-10", "done", "rule")]


def test_an_old_second_bill_is_judged_while_its_thing_is_closed(conn):
    """Else February's paper would take the row for its own, and January's second bill would be gone."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10), matter_state="open")
    matters.update_item(conn, item, NOW, nudge=1)
    matter = conn.execute("SELECT matter_id FROM item WHERE id = ?", (item,)).fetchone()[0]
    from_before(conn, item, (date(2027, 1, 10), date(2027, 1, 10)), (date(2027, 2, 10), date(2027, 1, 12)))
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 8), ZONE, NOW)
    periods.place_period(conn, item, date(2027, 2, 10), None, ZONE, NOW, new=False)
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 9), ZONE, NOW)
    assert [row[:3] for row in rows(conn, item)] == [
        ("2027-01-10", "2027-01-10", "open"),
        ("2027-01-12", "2027-01-12", "open"),
        ("2027-02-10", "2027-02-10", "open"),
    ]


def test_an_old_second_bill_goes_by_its_due_day_against_the_items_end(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10), end=date(2027, 1, 31))
    matters.update_item(conn, item, NOW, nudge=1)
    from_before(conn, item, (date(2027, 1, 10), date(2027, 1, 10)), (date(2027, 2, 10), date(2027, 1, 12)))
    periods.ensure_rows(conn, date(2027, 1, 13), ZONE, NOW)
    assert second(conn, item) == [("2027-01-12", "2027-01-12", "open")]


def test_an_old_row_of_a_broken_rule_stops_no_other_items(conn):
    broken, item = (monthly_due(conn, day=10, on=date(2027, 1, 10)) for _ in range(2))
    for each in (broken, item):
        from_before(conn, each, (date(2027, 1, 10), date(2027, 1, 10)), (date(2027, 2, 10), date(2027, 1, 12)))
    conn.execute("UPDATE item SET rule = '{' WHERE id = ?", (broken,))
    periods.ensure_rows(conn, date(2027, 1, 8), ZONE, NOW)
    assert second(conn, item) == [("2027-01-12", "2027-01-12", "open")]
    assert second(conn, broken) == []


def test_a_bill_paid_while_its_item_was_dropped_comes_back_paid(conn):
    item, _ = february(conn, extras=0)
    matters.set_state(conn, item, "cancelled", NOW)
    matters.close(conn, item, "2027-02-10", "owner", NOW)
    matters.set_state(conn, item, "open", NOW)
    assert [row[:3] for row in rows(conn, item)] == [("2027-02-10", "2027-02-10", "done")]


@pytest.mark.parametrize("ahead", [1, 2])
def test_an_old_bill_due_before_the_items_first_day_gives_the_month_back(conn, ahead):
    """The month before's bill, paid, stood in February's place, or in March's when February's paper was there."""
    item = monthly_due(conn, day=15, on=date(2027, 1, 15))
    matters.update_item(conn, item, NOW, nudge=1)
    own = [date(2027, month, 15) for month in range(1, ahead + 1)]
    lost = date(2027, ahead + 1, 15)
    from_before(conn, item, *((day, day) for day in own), (lost, date(2026, 12, 15)))
    matters.close(conn, item, lost.isoformat(), "owner", NOW)
    for today in (date(2026, 12, 24), lost - timedelta(days=20)):
        periods.ensure_rows(conn, today, ZONE, NOW)
        assert second(conn, item) == [("2027-01-16", "2026-12-15", "done")]
    assert [row[0] for row in conn.execute("SELECT occurrence FROM item_done WHERE item_id = ?", (item,))] == [
        "2027-01-16"
    ]
    assert [row[:3] for row in rows(conn, item) if row[2] == "open"] == [
        (day.isoformat(), day.isoformat(), "open") for day in [*own, lost]
    ]


def test_a_row_that_says_what_it_is_is_not_judged_with_the_old_ones(conn):
    """Its due day was corrected; it is still February's own."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    from_before(conn, item, (date(2027, 1, 10), date(2027, 1, 10)))
    periods.add_row(conn, item, date(2027, 2, 10), date(2027, 1, 12), None, "filing", NOW)
    periods.ensure_rows(conn, date(2027, 1, 8), ZONE, NOW)
    assert second(conn, item) == []
    assert ("2027-02-10", "2027-01-12", "open", "filing") in rows(conn, item)


def test_an_old_row_already_passed_stays_where_it_is(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1)
    from_before(conn, item, (date(2027, 1, 10), date(2027, 1, 10)), (date(2027, 2, 10), date(2027, 1, 12)))
    periods.ensure_rows(conn, date(2027, 2, 11), ZONE, NOW)
    assert second(conn, item) == []
    assert ("2027-02-10", "2027-01-12", "open", "filing") in rows(conn, item)


def test_a_second_bill_of_a_plain_item_lapses_by_its_due_day(conn):
    """Its cycle may be the day after."""
    item, matter = february(conn, nudge=0, extras=2)
    assert [row[0] for row in second(conn, item)] == ["2027-02-09", "2027-02-11"]
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 10), ZONE, NOW)
    assert [row[2] for row in second(conn, item)] == ["lapsed", "lapsed"]


def test_a_paper_opens_its_months_dropped_row_at_once(conn):
    item, matter = february(conn, extras=0)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 1), ZONE, NOW)
    matters.update_matter(conn, matter, state="open", now=NOW)
    assert periods.place_period(conn, item, date(2027, 2, 12), None, ZONE, NOW, new=False)[0] == "adopted"
    assert rows(conn, item) == [("2027-02-10", "2027-02-12", "open", "filing")]


# ---- the last bill before an end (#760) -----------------------------------------------------------------------------


def last_bill(conn, *, nudge=1, due_on=date(2027, 2, 8), day=10, end="2027-02-09"):
    """A bill until 9 February whose last paper is due before that and before the rule's own day."""
    item = monthly_due(conn, day=day, on=date(2027, 1, day), matter_state="open")
    matters.update_item(conn, item, NOW, nudge=nudge, end_date=end)
    status, _ = periods.place_period(conn, item, due_on, None, ZONE, NOW, new=False)
    assert status == "added"
    return item, conn.execute("SELECT matter_id FROM item WHERE id = ?", (item,)).fetchone()[0]


@pytest.mark.parametrize("today", [date(2027, 1, 20), date(2027, 2, 9), date(2027, 2, 11), date(2027, 3, 1)])
@pytest.mark.parametrize("day", [10, 20])
def test_the_last_bill_due_before_the_end_waits_until_paid(conn, today, day):
    """The rule's own day is after the end; it was dropped, and the bill never reminded of."""
    item, _ = last_bill(conn, day=day)
    periods.ensure_rows(conn, today, ZONE, NOW)
    assert rows(conn, item)[-1] == (f"2027-02-{day}", "2027-02-08", "open", "filing")


def test_the_last_bill_comes_back_with_its_thing(conn):
    item, matter = last_bill(conn)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    assert rows(conn, item)[-1][2] == "dropped"
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    assert rows(conn, item)[-1] == ("2027-02-10", "2027-02-08", "open", "filing")


@pytest.mark.parametrize(
    ("nudge", "due_on"),
    [
        (0, date(2027, 2, 8)),  # its reminders go by the rule's day
        (1, date(2027, 2, 10)),  # due after the end too
    ],
)
def test_a_bill_past_the_end_goes(conn, nudge, due_on):
    item, _ = last_bill(conn, nudge=nudge, due_on=due_on)
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    assert rows(conn, item)[-1] == ("2027-02-10", due_on.isoformat(), "dropped", "filing")


def test_a_bill_due_later_than_its_day_comes_back_between_the_two(conn):
    """No end and no second bill: a late paper, and its thing opened again after the rule's day."""
    item = monthly_due(conn, day=10, on=date(2027, 1, 10), matter_state="open")
    matters.update_item(conn, item, NOW, nudge=1)
    matter = conn.execute("SELECT matter_id FROM item WHERE id = ?", (item,)).fetchone()[0]
    periods.ensure_rows(conn, date(2027, 1, 11), ZONE, NOW)
    periods.place_period(conn, item, date(2027, 2, 20), None, ZONE, NOW, new=False)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 5), ZONE, NOW)
    assert [row[2] for row in rows(conn, item)] == ["dropped"]
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 12), ZONE, NOW)
    assert rows(conn, item)[0] == ("2027-02-10", "2027-02-20", "open", "filing")


@pytest.mark.parametrize("day", [5, 20])
def test_a_papers_day_wins_over_the_moved_rules_when_its_thing_comes_back(conn, day):
    """As if the thing had never been closed: February's bill is due when its paper says."""
    item, matter = last_bill(conn, end=None)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    moved(conn, item, day, date(2027, 2, day), date(2027, 1, 20))
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    february = [row for row in rows(conn, item) if row[0][:7] == "2027-02" and row[2] == "open"]
    assert february == [("2027-02-10", "2027-02-08", "open", "filing")]


def test_an_old_rules_dropped_bill_comes_not_back_beside_a_paid_one(conn):
    item, _ = last_bill(conn, end=None)
    matters.update_item(conn, item, NOW, end_date="2027-01-31")
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    moved(conn, item, 5, date(2027, 2, 5), date(2027, 1, 20))
    periods.add_row(conn, item, date(2027, 2, 5), date(2027, 2, 5), None, "rule", NOW)
    matters.close(conn, item, "2027-02-05", "owner", NOW)
    matters.update_item(conn, item, NOW, end_date="2027-02-09")
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    february = [row for row in rows(conn, item) if row[0][:7] == "2027-02"]
    assert [row[:3] for row in february] == [
        ("2027-02-05", "2027-02-05", "done"),
        ("2027-02-10", "2027-02-08", "dropped"),
    ]


def test_a_bill_still_owed_comes_back_with_its_thing_after_the_items_end(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10), matter_state="open")
    matters.update_item(conn, item, NOW, nudge=1, end_date="2027-01-10")
    matter = conn.execute("SELECT matter_id FROM item WHERE id = ?", (item,)).fetchone()[0]
    periods.ensure_rows(conn, date(2027, 1, 3), ZONE, NOW)
    periods.place_period(conn, item, date(2027, 1, 13), None, ZONE, NOW, new=False)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 4), ZONE, NOW)
    assert [row[2] for row in rows(conn, item)] == ["dropped"]
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 11), ZONE, NOW)
    assert rows(conn, item) == [("2027-01-10", "2027-01-13", "open", "filing")]  # and no February


def test_a_bill_due_before_its_thing_was_closed_stays_owed(conn):
    """The rule's own day is still ahead, the paper's has passed."""
    item, matter = last_bill(conn, end=None)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 9), ZONE, NOW)
    assert ("2027-02-10", "2027-02-08", "open", "filing") in rows(conn, item)


def test_a_plain_items_paper_past_the_rules_day_comes_not_back(conn):
    """It reminds by the rule's day, which passed while its thing was closed."""
    item, matter = last_bill(conn, nudge=0, due_on=date(2027, 2, 20), end=None)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 5), ZONE, NOW)
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 2, 12), ZONE, NOW)
    assert ("2027-02-10", "2027-02-20", "dropped", "filing") in rows(conn, item)


def test_a_bills_dropped_day_of_the_old_rule_gives_way_to_the_new_one(conn):
    """No paper gave it: only the rule did."""
    item, matter = february(conn, extras=0)
    matters.update_matter(conn, matter, state="closed", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 20), ZONE, NOW)
    moved(conn, item, 20, date(2027, 2, 20), date(2027, 1, 20))
    matters.update_matter(conn, matter, state="open", now=NOW)
    periods.ensure_rows(conn, date(2027, 1, 21), ZONE, NOW)
    assert [row[:3] for row in rows(conn, item)] == [
        ("2027-02-10", "2027-02-10", "dropped"),
        ("2027-02-20", "2027-02-20", "open"),
    ]


def test_a_bill_of_a_day_before_the_end_due_after_it_stays_in_sight(conn):
    item = monthly_due(conn, day=10, on=date(2027, 1, 10))
    matters.update_item(conn, item, NOW, nudge=1, end_date="2027-01-15")
    periods.ensure_rows(conn, TODAY, ZONE, NOW)
    periods.place_period(conn, item, date(2027, 1, 18), None, ZONE, NOW, new=False)
    periods.ensure_rows(conn, date(2027, 1, 9), ZONE, NOW)
    assert rows(conn, item) == [("2027-01-10", "2027-01-18", "open", "filing")]
