"""#953: "paid" said once more, or after another member's press, closed the next month's bill, up to 31 days early."""

from datetime import date

import pytest

from klepa_core import periods
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_paid_said import MEMBER, OWNER, ZONE, bill, scene  # noqa: F401  (a fixture)
from test_plan_tools import box, rows  # noqa: F401  (a fixture)
from test_tools import NOW, store

DAY = 24 * 3600
OPEN = "SELECT due_on FROM due_period WHERE state = 'open' ORDER BY due_on"


def paid(scene, item, after=0, who=OWNER, run="run-9", **more):  # noqa: F811
    """A person's "paid" in a message of its own, some time after now."""
    scene[0].reminders.clock = lambda: NOW + after
    turn(scene, who, run, "paid", 90 + int(run[4:]))
    return call(scene, "done", {"id": f"i{item}"} | more, run_id=run)


def test_said_twice_it_closes_nothing_more(scene):  # noqa: F811
    conn = scene[0].conn
    item, row = bill(conn)
    assert paid(scene, item)["closed"] == f"p{row}"
    left = rows(conn, OPEN)
    answer = paid(scene, item, 600, run="run-10")
    assert rows(conn, OPEN) == left == [("2027-02-16",)]
    assert (answer["status"], answer["row"], answer["occurrence"]) == ("already done", f"p{row}", "2027-01-16")
    assert (answer["paid_on"], answer["by"]) == ("2027-01-15 09:00", "this person")
    assert answer["next"] == {"row": f"p{row + 1}", "expected": "2027-02-16"}  # #1046: by the repeat alone
    assert "closed" not in answer
    assert "Nothing was changed" in answer["say"]


def test_after_the_other_ones_press(scene):  # noqa: F811
    conn = scene[0].conn
    item, _ = bill(conn)
    scene[0].reminders.close_occurrence(item, "2027-01-16", "member", NOW, by_klepa=False)
    assert paid(scene, item, 600)["by"] == "Member"
    assert rows(conn, OPEN) == [("2027-02-16",)]


@pytest.mark.parametrize("more", [{"date": "2027-02-16"}, {"row": True}])
def test_the_next_one_by_its_name_is_paid_early(scene, more):  # noqa: F811
    conn = scene[0].conn
    item, row = bill(conn)
    paid(scene, item)
    more = {"row": f"p{row + 1}"} if "row" in more else more
    assert paid(scene, item, 2 * DAY, run="run-10", **more)["status"] == "done"
    assert rows(conn, OPEN) == []


def test_a_receipt_that_names_no_month_closes_nothing_either(scene):  # noqa: F811
    conn = scene[0].conn
    item, _ = bill(conn)
    paid(scene, item)
    store(conn, "receipt", "owner", "receipt.pdf", private=False)
    answer = paid(scene, item, 600, run="run-10", evidence="receipt")
    assert answer["status"] == "already done"
    assert rows(conn, "SELECT evidence FROM item_done") == [(None,)]  # whose receipt it is is not known


@pytest.mark.parametrize(
    ("after", "closes"), [(10, False), (16, False), (17, True), (22, True), (30, True), (40, True)]
)
def test_some_days_before_the_next_one_it_is_that_one(scene, after, closes):  # noqa: F811
    """The review: the rent is often paid early, and a mark of weeks ago is no payment said again. Of the 16th of
    January, marked on the 15th, and the 16th of February the middle is the 31st."""
    item, _ = bill(scene[0].conn)
    paid(scene, item)
    assert (paid(scene, item, after * DAY, run="run-10")["status"] == "done") is closes


@pytest.mark.parametrize(
    ("marked", "said", "closes"),
    [
        (14, 23, False),  # on the 29th: the 7th of February is the middle
        (14, 24, True),
        (27, 29, False),  # on the 11th, two days later the next is three days off
        (28, 30, True),  # Klepa asks for it from the 14th
    ],
)
def test_one_marked_late_is_as_young_as_its_mark(scene, marked, said, closes):  # noqa: F811
    item, _ = bill(scene[0].conn)
    paid(scene, item, marked * DAY)
    assert (paid(scene, item, said * DAY, run="run-10")["status"] == "done") is closes


def test_one_marked_early_is_as_young_as_its_day(scene):  # noqa: F811
    """Due on the 25th of January: on the 7th of February its day is nearer than the next."""
    item, _ = bill(scene[0].conn, day="2027-01-25")
    paid(scene, item)
    periods.ensure_rows(scene[0].conn, date(2027, 2, 7), ZONE, NOW)
    answer = paid(scene, item, 23 * DAY, run="run-10")
    assert (answer["status"], answer["next"]["expected"]) == ("already done", "2027-02-25")


def test_it_names_the_one_marked_last(scene):  # noqa: F811
    """January's was marked before the late December's: a second "paid" is December's again."""
    conn = scene[0].conn
    item, _ = bill(conn)
    paid(scene, item)
    late = periods.add_row(conn, item, date(2026, 12, 16), date(2026, 12, 16), None, "filing", NOW)
    assert paid(scene, item, 3 * DAY, run="run-10", row=f"p{late}")["status"] == "done"
    assert paid(scene, item, 3 * DAY + 600, run="run-11")["row"] == f"p{late}"


def test_the_mark_of_a_period_that_is_no_more_counts_for_nothing(scene):  # noqa: F811
    conn = scene[0].conn
    item, row = bill(conn)
    paid(scene, item)
    conn.execute("UPDATE due_period SET state = 'dropped' WHERE id = ?", (row,))
    assert paid(scene, item, 600, run="run-10")["closed"] == f"p{row + 1}"


@pytest.mark.parametrize(("sent", "of_it", "closes"), [(12, True, True), (12, False, False), (-1, True, False)])
def test_the_mornings_message_asked_for_the_other_since(scene, sent, of_it, closes):  # noqa: F811
    """Two were overdue: one is paid in the evening, the morning asks for the other, and "paid" answers that."""
    conn = scene[0].conn
    item, _ = bill(conn, day="2027-01-10")
    other = periods.add_row(conn, item, date(2027, 1, 12), date(2027, 1, 12), None, "filing", NOW)
    conn.execute("DELETE FROM due_period WHERE item_id = ? AND due_on > '2027-01-12'", (item,))
    paid(scene, item)
    nudge = conn.execute(
        "INSERT INTO bill_nudge(person_id, day, template, state, queued_at, sent_at) "
        "VALUES ('owner', '2027-01-15', 'x', 'sent', ?, ?)", (NOW, NOW + sent * 3600),
    ).lastrowid  # fmt: skip
    rows_of = f"[{other if of_it else other + 1000}]"
    conn.execute("INSERT INTO bill_nudge_line(nudge_id, item_id, row_ids, text) VALUES (?, ?, ?, 'x')",
                 (nudge, item, rows_of))  # fmt: skip
    assert (paid(scene, item, 13 * 3600, run="run-10")["status"] == "done") is closes


def test_a_mark_no_member_made_names_nobody(scene):  # noqa: F811
    conn = scene[0].conn
    item, _ = bill(conn)
    scene[0].reminders.close_occurrence(item, "2027-01-16", "core", NOW, by_klepa=False)
    assert "by" not in paid(scene, item, 600)


def test_a_bill_never_paid_yet_is_paid_early(scene):  # noqa: F811
    item, row = bill(scene[0].conn, day="2027-02-10")
    assert paid(scene, item)["closed"] == f"p{row}"


def test_of_two_that_wait_a_second_word_the_same_day_is_asked_about(scene):  # noqa: F811
    """One was paid a moment ago, and the other is overdue too: only the person knows whether they mean it."""
    conn = scene[0].conn
    item, row = bill(conn, day="2027-01-10")
    conn.execute("UPDATE due_period SET due_on = '2027-01-12', extra = 1 WHERE item_id = ? AND id != ?", (item, row))
    [other] = [one[0] for one in rows(conn, "SELECT id FROM due_period WHERE state = 'open' AND id != ?", row)]
    assert paid(scene, item)["open"] == [f"p{other}"]
    answer = paid(scene, item, 600, run="run-10")
    assert (answer["status"], answer["next"]["row"]) == ("already done", f"p{other}")
    assert paid(scene, item, 2 * DAY, run="run-11")["closed"] == f"p{other}"


def test_taken_back_it_may_be_said_again(scene):  # noqa: F811
    item, row = bill(scene[0].conn)
    paid(scene, item)
    call(scene, "done", {"id": f"i{item}", "undo": True}, run_id="run-9")
    assert paid(scene, item, 600, run="run-10")["closed"] == f"p{row}"
