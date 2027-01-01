"""#1285: every bill that had come was paid, and the month's summary told the next five, made by the repeat and with no
paper yet, one by one as debts. Now Core knows a bill whose paper has not come, and the writer tells them together."""

import json
import re
from datetime import date, datetime

import pytest

from klepa_core import matters, periods
from klepa_core.host.instruction import week_instruction
from klepa_core.host.served import AWAITED, EXPECTED
from klepa_core.week import WeekItem, WeekRefused
from test_expected_payment import paid_bill, shown
from test_memory_tools import call, mem  # noqa: F401  (mem is a fixture)
from test_memory_tools import turn as telling
from test_paid_said import OWNER, scene  # noqa: F401  (a fixture)
from test_plan_tools import box  # noqa: F401  (a fixture)
from test_summaries import item, lines_of, nine, turn, write
from test_tools import store
from test_week import ZONE, make_week
from test_whose_things import sent

FIRST, LAST = date(2027, 4, 1), date(2027, 4, 30)
MARCH, APRIL = date(2027, 3, 12), date(2027, 4, 12)
AT = nine("2027-04-01")()


@pytest.fixture
def wk(core_db):
    return make_week(core_db, clock=nine("2027-04-01"))


def paper(conn, name, made, *facts, kind="added", row=None):
    """A paper that was filed to the bill, with its date facts (a value and its words)."""
    store(conn, name, "owner", f"{name}.pdf")
    extraction = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES (?, 'h', 'shared', 'done', 1)",
        (name,),
    ).lastrowid
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, 1, 'done', 1)",
        (extraction, name),
    )
    conn.execute(
        "INSERT INTO filing_effect(filing_id, kind, item_id, row_id, created_at) VALUES (?, ?, ?, ?, 1)",
        (extraction, kind, made, row),
    )
    for number, (value, quote) in enumerate(facts):
        conn.execute(
            "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, "
            "source_evidence_id, source_page, quote, status, derived_under_external, created_by, created_at) "
            "VALUES (?, 1, 'shared', 'its day', 'date', ?, 'record', ?, 1, ?, 'extracted', 1, 'core', 1)",
            (f"{name}-{number}", value, name, quote),
        )


def bill(conn, text, *, before="filing", paid=True, day=MARCH, source="document", this="rule", facts=None):
    """A monthly bill: the period before this one, and this one, each by a paper or by the repeat."""
    made = item(conn, text, kind="due", day=day.isoformat(), rule={"kind": "monthly", "day": day.day}, todo=True,
                nudge=1, source=source)  # fmt: skip
    following = day.replace(month=day.month + 1)
    old = periods.add_row(conn, made, day, day, None, before, AT)
    new = periods.add_row(conn, made, following, following, None, this, AT)
    if before == "filing":
        paper(conn, f"{text}-paper", made, *(facts or [(day.isoformat(), f"pay by {day:%d.%m.%Y}")]), row=old)
    if paid:
        matters.close(conn, made, day.isoformat(), "owner", AT)
    return made, old, new


def awaited(conn, period):
    row = conn.execute("SELECT * FROM due_period WHERE id = ?", (period,)).fetchone()
    return periods.awaited(conn, row, ZONE)


def month(week):
    return {one.id: one for one in week.items("owner", FIRST, LAST, left=True, month=True)}


def test_the_writer_is_told_that_the_bill_has_not_come(wk):
    bill(wk.conn, "internet")
    assert lines_of(wk, "2027-04-01")["internet"] == (
        "must | due | Monday 2027-04-12 | usually due about that day, which no paper names: say it so | "
        "its bill has not come yet; the one before is paid"
    )


def test_a_day_a_person_set_changes_nothing_of_it(wk):
    """`expected` is of the day alone: a person's day is no guess, and still no bill has come."""
    made, _, new = bill(wk.conn, "internet")
    wk.conn.execute("UPDATE item SET person_at = ? WHERE id = ?", (AT, made))
    assert awaited(wk.conn, new)
    assert lines_of(wk, "2027-04-01")["internet"] == (
        "must | due | Monday 2027-04-12 | its bill has not come yet; the one before is paid"
    )


def test_one_before_that_is_still_open_is_not_called_paid(wk):
    _, old, new = bill(wk.conn, "internet", paid=False)
    found = month(wk)
    assert found[f"p{new}"].note == "its bill has not come yet"
    assert (found[f"lp{old}"].weight, found[f"lp{old}"].awaited) == ("must", False)


@pytest.mark.parametrize("more", [
    {"this": "filing"},  # its paper is here
    {"before": "rule"},  # the last one came with no paper either: rent
    {"before": "rule", "source": "person"},
    {"facts": [("2027-03-12", "to be paid by the 12th of every month")]},  # the contract says all of them
    {"facts": [("---12", "by the 12th")]},
    {"facts": [("2027-03-12", "first part"), ("2027-04-12", "second part by 12.04.2027")]},
])  # fmt: skip
def test_a_bill_that_is_here_or_never_has_a_paper_stays_a_must_with_its_day(wk, more):
    _, _, new = bill(wk.conn, "internet", **more)
    assert not awaited(wk.conn, new)
    assert month(wk)[f"p{new}"].weight == "must"


def test_a_paper_of_long_ago_is_no_sign_when_the_last_ones_came_without(wk):
    made, _, _ = bill(wk.conn, "internet", day=date(2027, 1, 12))
    for day in (date(2027, 3, 12), APRIL):
        last = periods.add_row(wk.conn, made, day, day, None, "rule", AT)
    assert not awaited(wk.conn, last)


def test_a_paper_that_left_no_period_counts_by_its_day(wk):
    """The catch-up keeps no period from before its month: the paper's own day tells of it."""
    made = item(wk.conn, "internet", kind="due", day=MARCH.isoformat(), rule={"kind": "monthly", "day": 12}, todo=True,
                nudge=1, source="document")  # fmt: skip
    new = periods.add_row(wk.conn, made, APRIL, APRIL, None, "rule", AT)
    assert not awaited(wk.conn, new)
    paper(wk.conn, "old", made, (MARCH.isoformat(), "pay by 12.03.2027"))
    assert awaited(wk.conn, new)


@pytest.mark.parametrize(("first", "waits"), [(date(2027, 1, 12), True), (date(2026, 9, 12), False)])
def test_with_no_period_known_an_older_paper_will_do(wk, first, waits):
    """Its one paper is of some months ago, and nothing tells how the months between went."""
    made = item(wk.conn, "waste", kind="due", day=first.isoformat(), rule={"kind": "monthly", "day": 12}, todo=True,
                nudge=1, source="document")  # fmt: skip
    new = periods.add_row(wk.conn, made, APRIL, APRIL, None, "rule", AT)
    paper(wk.conn, "old", made, (first.isoformat(), f"pay by {first:%d.%m.%Y}"))
    assert awaited(wk.conn, new) is waits
    periods.add_row(wk.conn, made, MARCH, MARCH, None, "rule", AT)  # a month that came without one
    assert not awaited(wk.conn, new)


@pytest.mark.parametrize("day", ["2027-03-12", "2027-03-20"])
def test_a_contract_with_one_day_does_not_make_rent_a_bill_that_comes(wk, day):
    """Each period came by the repeat: that its one paper names a day tells nothing."""
    made, _, new = bill(wk.conn, "rent", before="rule")
    paper(wk.conn, "contract", made, (day, "signed or first paid on that day"))
    assert not awaited(wk.conn, new)


def test_another_date_of_an_old_paper_bridges_no_month(wk):
    made, _, _ = bill(wk.conn, "internet", day=date(2027, 2, 12),
                      facts=[("2027-02-12", "pay by 12.02.2027"), ("2027-03-15", "next reading")])  # fmt: skip
    last = periods.add_row(wk.conn, made, APRIL, APRIL, None, "rule", AT)
    assert not awaited(wk.conn, last)


def test_with_no_period_known_only_the_bill_s_own_day_counts(wk):
    made = item(wk.conn, "waste", kind="due", day="2027-01-12", rule={"kind": "monthly", "day": 12}, todo=True,
                nudge=1, source="document")  # fmt: skip
    new = periods.add_row(wk.conn, made, APRIL, APRIL, None, "rule", AT)
    paper(wk.conn, "old", made, ("2027-01-28", "signed on 28.01.2027"))
    assert not awaited(wk.conn, new)


def test_with_no_period_known_a_receipt_says_nothing(wk):
    made = item(wk.conn, "rent", kind="due", day=MARCH.isoformat(), rule={"kind": "monthly", "day": 12}, todo=True,
                nudge=1, source="document")  # fmt: skip
    new = periods.add_row(wk.conn, made, APRIL, APRIL, None, "rule", AT)
    paper(wk.conn, "receipt", made, (MARCH.isoformat(), "received on 12.03.2027"), kind="closed")
    assert not awaited(wk.conn, new)


def test_a_second_bill_of_the_month_before_is_not_the_one_before(wk):
    made, _, new = bill(wk.conn, "internet", before="rule")
    periods.add_row(wk.conn, made, date(2027, 3, 20), date(2027, 3, 20), None, "filing", AT, extra=True)
    assert not awaited(wk.conn, new)


def test_a_paper_that_only_changed_the_bill_is_here_too(wk):
    made, _, new = bill(wk.conn, "internet")
    paper(wk.conn, "april", made, (APRIL.isoformat(), "pay by 12.04.2027"), kind="closed")
    assert not awaited(wk.conn, new)


@pytest.mark.parametrize(("rule", "before", "this"), [
    ({"kind": "monthly", "day": 31}, date(2027, 1, 31), date(2027, 2, 28)),
    ({"kind": "yearly", "month": 4, "day": 12}, date(2026, 4, 12), APRIL),
    ({"kind": "months", "every": 3}, date(2027, 1, 12), APRIL),
])  # fmt: skip
@pytest.mark.parametrize("known", [True, False])
def test_short_months_and_rarer_bills(wk, rule, before, this, known):
    made = item(wk.conn, "tax", kind="due", day=before.isoformat(), rule=rule, todo=True, nudge=1,
                source="document")  # fmt: skip
    if known:
        periods.add_row(wk.conn, made, before, before, None, "filing", AT)
    new = periods.add_row(wk.conn, made, this, this, None, "rule", AT)
    paper(wk.conn, "old", made, (before.isoformat(), f"pay by {before:%d.%m.%Y}"))
    assert awaited(wk.conn, new)


def test_a_receipt_is_no_bill(wk):
    made, old, new = bill(wk.conn, "rent", before="rule")
    paper(wk.conn, "receipt", made, (MARCH.isoformat(), "received on 12.03.2027"), kind="closed", row=old)
    assert not awaited(wk.conn, new)


def test_a_paper_of_the_same_matter_with_this_very_day_is_taken_for_it(wk):
    """One that came silently gives no period where a person set the day since (#1010)."""
    made, _, new = bill(wk.conn, "internet")
    home = matters.new_matter(wk.conn, space_id="shared", title="Home", notes="", created_by="owner", now=AT)
    wk.conn.execute("UPDATE item SET matter_id = ? WHERE id = ?", (home, made))
    paper(wk.conn, "april", item(wk.conn, "other"), (APRIL.isoformat(), "pay by 12.04.2027"))
    assert awaited(wk.conn, new)
    matters.link_record(wk.conn, home, "april", "core", 1)
    assert not awaited(wk.conn, new)


def test_one_overdue_without_a_paper_still_must_be_told(wk):
    made, _, new = bill(wk.conn, "internet", day=date(2027, 2, 12))
    found = month(wk)[f"lp{new}"]
    assert (found.weight, found.note, made > 0) == ("must", "no bill of it has come", True)


def test_told_together_without_names_or_days(wk):
    for name in ("internet", "electricity", "water"):
        bill(wk.conn, name)
    item(wk.conn, "dentist", day="2027-04-14", at="14:30")
    write(wk, turn(wk, "2027-04-01"), "The dentist is on 14 April at 14:30. The usual bills come towards the middle.")


def test_none_of_them_is_ever_left_out(wk):
    ids = [f"p{bill(wk.conn, name)[2]}" for name in ("internet", "water")]
    summary = turn(wk, "2027-04-01")
    for _ in range(2):
        with pytest.raises(WeekRefused, match=f"never left out: {ids[0]}"):
            write(wk, summary, "The usual bills come towards the middle.", left_out=ids[:1])
        with pytest.raises(WeekRefused, match="never left out"):
            write(wk, summary, "", left_out=ids)
        with pytest.raises(WeekRefused, match="text: write it"):
            write(wk, summary, "")


def test_the_length_that_is_promised_is_the_one_that_is_checked(wk):
    for name in ("internet", "water", "heating", "waste", "power", "phone"):
        bill(wk.conn, name)
    summary = turn(wk, "2027-04-01")
    most = int(re.search(r"At most (\d+) characters", wk.turn_text(summary))[1])
    with pytest.raises(WeekRefused, match=f"at most {most} characters"):
        write(wk, summary, "a" * (most + 1))
    write(wk, summary, "a" * most)


def test_core_s_own_text_has_them_in_one_line(wk):
    for name in ("internet", "water"):
        bill(wk.conn, name)
    bill(wk.conn, "electricity", this="filing", day=date(2027, 3, 20))
    wk.queue_day("2027-04-01")
    wk.send_pending()  # no turn ran
    text = sent(wk)[0]
    assert wk.locale.text("summary_awaited").format(bills="internet, water") in text
    assert text.count("internet") == text.count("water") == 1
    assert "20.04 · 📄 Due: electricity" in text


def test_core_s_own_text_goes_also_when_there_is_nothing_else(core_db):
    wk = make_week(core_db, clock=nine("2027-04-01"), when_empty=False)
    bill(wk.conn, "internet")
    wk.queue_day("2027-04-01")
    wk.send_pending()
    assert "internet" in sent(wk)[0]


def test_the_week_says_it_too(core_db):
    week = make_week(core_db, clock=nine("2027-04-12"))
    bill(week.conn, "internet", day=date(2027, 3, 14))
    assert "its bill has not come yet; the one before is paid" in lines_of(week, "2027-04-12")["internet"]


def test_who_pays_it_is_not_said_before_it_is_here(wk):
    """A bill of the household is the owner's to pay, and the other member reads of it too."""
    _, _, new = bill(wk.conn, "internet")
    _, _, here = bill(wk.conn, "nursery", this="filing")
    found = {one.id: one.others for one in wk.items("member", FIRST, LAST, left=True, month=True)}
    assert found == {f"p{new}": (), f"p{here}": ("owner",)}


def test_it_is_kept_with_the_summary(wk):
    _, _, new = bill(wk.conn, "internet")
    found = month(wk)[f"p{new}"]
    assert WeekItem.from_data(json.loads(json.dumps(found.as_data(stored=True)))) == found
    assert found.as_data()["bill"] == "not come yet"


def test_the_chat_knows_it(scene):  # noqa: F811
    made, january, _ = paid_bill(scene)
    view = shown(scene, made)
    assert [one.get("bill") for one in view["rows"]] == [None, "not come yet"]
    assert view["rows"][0]["row"] == f"p{january}"
    assert view["say"] == f"{EXPECTED}. {AWAITED}"


@pytest.mark.parametrize(("day", "bill"), [("2027-02-16", "not come yet"), ("2027-02-17", None)])
def test_one_whose_day_is_over_is_to_pay_in_the_chat(scene, day, bill):  # noqa: F811
    """Its paper may have been lost: kept out of what is to pay, nobody would hear of it."""
    made, january, _ = paid_bill(scene)
    scene[0].reminders.clock = lambda: datetime.fromisoformat(f"{day}T12:00+01:00").timestamp()
    late = next(one for one in shown(scene, made)["rows"] if one["row"] == f"p{january + 1}")
    assert (late["state"], late.get("bill")) == ("open", bill)


@pytest.mark.parametrize("by_person", [False, True])
def test_paid_said_again_names_the_next_one_as_one_to_come(scene, by_person):  # noqa: F811
    made, january, _ = paid_bill(scene)
    if by_person:
        scene[0].conn.execute("UPDATE item SET person_at = 1 WHERE id = ?", (made,))
    telling(scene, OWNER, "run-5", "paid", 95)
    answer = call(scene, "done", {"id": f"i{made}"}, run_id="run-5")
    assert answer["status"] == "already done"
    day = "due_on" if by_person else "expected"
    assert answer["next"] == {"row": f"p{january + 1}", day: "2027-02-16", "bill": "not come yet"}
    assert answer["say"].endswith(AWAITED)


def test_the_chat_is_told_to_keep_them_out_of_what_is_to_pay():
    """Seen with the real model: seven payments with a day each, and below that five of them had not come."""
    assert "list only the others with their days" in AWAITED
    assert "in one sentence and without their days" in AWAITED


def test_the_instruction_speaks_of_it():
    assert '"its bill has not come yet"' in week_instruction("en")
