"""#953: "paid" said once more, or after another member's press, closed the next month's bill, up to 31 days early."""

import pytest

from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_paid_said import MEMBER, OWNER, bill, scene  # noqa: F401  (a fixture)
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
    assert answer["next"] == {"row": f"p{row + 1}", "due_on": "2027-02-16"}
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


@pytest.mark.parametrize(("after", "closes"), [(28 * DAY, False), (30 * DAY, True)])
def test_the_next_one_is_paid_once_klepa_asks_for_it(scene, after, closes):  # noqa: F811
    """She asks for it two days before its day: from the 14th for the 16th of February."""
    item, _ = bill(scene[0].conn)
    paid(scene, item)
    assert (paid(scene, item, after, run="run-10")["status"] == "done") is closes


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
