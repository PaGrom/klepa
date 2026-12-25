"""#981: a paper explained after it was sent lies in one thing, the person's, and not in the filing's own too."""

from datetime import date

import pytest

from helpers import MEMBER, OWNER
from klepa_core import filing, matters
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, fcall, filing_run  # noqa: F401
from test_memory_tools import call
from test_plan_tools import box, mem  # noqa: F401
from test_tools import NOW, issue, store

LESSONS = {"title": "Violin lessons", "records": ["r1"]}


def filed(fb, record="r1", *, title="Payment", owner="owner", private=False, over=True, run_id="fil-1", **more):  # noqa: F811
    """A thing a filing made for its record; the record is stored first."""
    conn = fb[0].conn
    store(conn, record, owner, f"{record}.pdf", private=private)
    filing_run(conn, record, fresh=False, run_id=run_id)
    made = fcall(fb, "matter", {"title": title, "records": [record]} | more, run_id=run_id)
    assert made["status"] == "made"
    if over:
        conn.execute("UPDATE filing SET state = 'done'")
    return made["id"]


def says(fb, params, who="owner", run_id="talk", tool="matter"):  # noqa: F811
    issue(fb[0].conn, OWNER if who == "owner" else MEMBER, run_id)
    return call(fb, tool, params, run_id=run_id)


def things(fb):  # noqa: F811
    """The open things: id, title and records."""
    conn = fb[0].conn
    return [
        (f"m{row['id']}", row["title"], [record["id"] for record in matters.records_of(conn, row["id"])])
        for row in conn.execute("SELECT * FROM matter WHERE state = 'open' ORDER BY id")
    ]


def test_a_new_thing_for_the_record_is_the_filings_own_renamed(fb):  # noqa: F811
    thing = filed(fb)
    answer = says(fb, LESSONS | {"notes": "8 lessons"})
    assert (answer["status"], answer["id"], answer["seen_by"]) == ("made", thing, "the whole family")
    assert "one thing" in answer["note"]
    assert things(fb) == [(thing, "Violin lessons", ["r1"])]
    assert fb[0].conn.execute("SELECT notes FROM matter").fetchone()[0] == "8 lessons"


def test_other_records_of_the_call_go_in_too(fb):  # noqa: F811
    thing = filed(fb)
    store(fb[0].conn, "r0", "owner", "plan.pdf")
    says(fb, {"title": "Violin lessons", "records": ["r0", "r1"]})
    assert [(one, title, sorted(records)) for one, title, records in things(fb)] == [
        (thing, "Violin lessons", ["r0", "r1"])
    ]


def test_two_papers_with_a_thing_each_become_one(fb):  # noqa: F811
    first, second = filed(fb), filed(fb, "r2", title="Payment two", run_id="fil-2")
    says(fb, {"title": "Violin lessons", "records": ["r1", "r2"]})
    assert things(fb) == [(first, "Violin lessons", ["r1", "r2"])]
    assert says(fb, {"id": second}, tool="matters", run_id="look")["matter"]["id"] == first


def test_the_record_put_into_a_thing_there_already_leaves_no_second(fb):  # noqa: F811
    lessons = says(fb, {"title": "Violin lessons"}, run_id="before")["id"]
    filed(fb)
    answer = says(fb, {"id": lessons, "records": ["r1"]})
    assert (answer["status"], "one thing" in answer["note"]) == ("changed", True)
    assert things(fb) == [(lessons, "Violin lessons", ["r1"])]


def test_its_old_id_still_leads_there(fb):  # noqa: F811
    """The model read the old one a call before."""
    lessons = says(fb, {"title": "Violin lessons"}, run_id="before")["id"]
    old = filed(fb)
    says(fb, {"id": lessons, "records": ["r1"]})
    assert says(fb, {"text": "pay", "date": "2027-02-01", "matter": old}, tool="plan", run_id="t2")["matter"] == lessons
    assert says(fb, {"id": old, "title": "Violin"}, run_id="t3")["id"] == lessons
    assert things(fb) == [(lessons, "Violin", ["r1"])]


def test_a_closed_thing_takes_none_in(fb):  # noqa: F811
    """What is planned there would be silent."""
    lessons = says(fb, {"title": "Violin lessons"}, run_id="before")["id"]
    old = filed(fb)
    says(fb, {"id": lessons, "records": ["r1"], "close": True})
    assert things(fb) == [(old, "Payment", ["r1"])]


# ---- what stays ------------------------------------------------------------------------------------------------------
def test_one_with_notes_stays(fb):  # noqa: F811
    old = filed(fb, notes="paid by card")
    says(fb, LESSONS)
    assert things(fb)[0][0] == old
    assert len(things(fb)) == 2


@pytest.mark.parametrize("dropped", [False, True])
def test_one_with_an_item_stays_also_a_dropped_one(fb, dropped):  # noqa: F811
    """Its reminders, periods and the undo of its drop hang on it."""
    old = filed(fb, over=False)
    item = fcall(fb, "plan", {"text": "pay", "date": "2027-02-01", "matter": old})["id"]
    fb[0].conn.execute("UPDATE filing SET state = 'done'")
    if dropped:
        says(fb, {"id": item}, tool="drop", run_id="t0")
    says(fb, LESSONS)
    assert len(things(fb)) == 2


def test_one_with_another_record_stays(fb):  # noqa: F811
    old = filed(fb, over=False)
    store(fb[0].conn, "r2", "owner", "two.pdf")
    fcall(fb, "matter", {"id": old, "records": ["r2"]})
    says(fb, LESSONS)
    assert len(things(fb)) == 2


@pytest.mark.parametrize("change", [{"title": "Receipts"}, {"notes": ""}, {"close": False}, {"records": ["r1"]}])
def test_one_a_person_touched_stays(fb, change):  # noqa: F811
    old = filed(fb)
    says(fb, {"id": old} | change, run_id="t0")
    says(fb, LESSONS)
    assert len(things(fb)) == 2


def test_one_a_person_made_stays(fb):  # noqa: F811
    store(fb[0].conn, "r1", "owner", "r1.pdf")
    says(fb, {"title": "Receipts", "records": ["r1"]}, run_id="t0")
    says(fb, LESSONS)
    assert len(things(fb)) == 2


def test_taken_once_the_next_new_thing_is_new(fb):  # noqa: F811
    """They want two after all."""
    filed(fb)
    says(fb, LESSONS)
    says(fb, {"title": "Taxes", "records": ["r1"]}, run_id="t2")
    assert [title for _, title, _ in things(fb)] == ["Violin lessons", "Taxes"]


def test_without_the_record_nothing_is_taken(fb):  # noqa: F811
    filed(fb)
    says(fb, {"title": "Violin lessons"})
    assert len(things(fb)) == 2


def test_a_turn_that_read_mail_takes_nothing_away(fb):  # noqa: F811
    filed(fb)
    issue(fb[0].conn, OWNER, "talk")
    fb[0].conn.execute(
        "INSERT INTO module_call(module_id, person_id, run_id, tool, args_sha256, outcome, bytes, at) "
        "VALUES ('mail', 'owner', 'talk', 'read', '', 'ok', 9, ?)",
        (NOW,),
    )
    call(fb, "matter", LESSONS, run_id="talk")
    assert len(things(fb)) == 2


# ---- two people ------------------------------------------------------------------------------------------------------
def test_the_other_member_may_say_what_a_family_paper_is(fb):  # noqa: F811
    thing = filed(fb)
    says(fb, LESSONS, who="member")
    assert things(fb) == [(thing, "Violin lessons", ["r1"])]


def test_a_private_thing_takes_nothing_from_the_family(fb):  # noqa: F811
    old = filed(fb)
    answer = says(fb, LESSONS | {"private": True}, who="member")
    assert (answer["id"] != old, "note" in answer) == (True, False)
    assert len(things(fb)) == 2


def test_ones_own_paper_in_a_private_thing_is_one(fb):  # noqa: F811
    thing = filed(fb, private=True)
    says(fb, LESSONS | {"private": True})
    assert things(fb) == [(thing, "Violin lessons", ["r1"])]


def test_a_refused_call_changes_nothing(fb):  # noqa: F811
    old = filed(fb, private=True)
    store(fb[0].conn, "r2", "owner", "two.pdf")
    with pytest.raises(ToolRefused, match="a family thing takes only family records"):
        says(fb, {"title": "Violin lessons", "records": ["r2", "r1"]})
    assert things(fb) == [(old, "Payment", ["r1"])]


# ---- a filing still at work ------------------------------------------------------------------------------------------
def test_a_filing_at_work_plans_on_in_the_thing_the_person_named(fb):  # noqa: F811
    lessons = says(fb, {"title": "Violin lessons"}, run_id="before")["id"]
    old = filed(fb, over=False)
    says(fb, {"id": lessons, "records": ["r1"]})
    planned = fcall(fb, "plan", {"text": "next lesson", "date": "2027-02-01", "matter": old})
    assert planned["matter"] == lessons


@pytest.mark.parametrize("there", [False, True])
def test_a_filing_at_work_does_not_name_it_anew(fb, there):  # noqa: F811
    if there:
        says(fb, {"title": "Violin lessons", "notes": "8 lessons"}, run_id="before")
    old = filed(fb, over=False)
    says(fb, {"id": "m1", "records": ["r1"]} if there else LESSONS | {"notes": "8 lessons"})
    store(fb[0].conn, "r2", "owner", "two.pdf")
    fcall(fb, "matter", {"id": old, "title": "Payment", "notes": "paid", "records": ["r2"]})
    assert things(fb) == [("m1", "Violin lessons", ["r1", "r2"])]
    assert fb[0].conn.execute("SELECT notes FROM matter WHERE id = 1").fetchone()[0] == "8 lessons"


def test_a_filing_may_still_change_what_it_made_itself(fb):  # noqa: F811
    old = filed(fb, over=False)
    fcall(fb, "matter", {"id": old, "title": "Payment of January"})
    assert things(fb) == [(old, "Payment of January", ["r1"])]


def test_a_filing_at_work_does_not_name_an_old_thing_anew_by_the_id_that_leads_there(fb):  # noqa: F811
    says(fb, {"title": "Violin lessons"}, run_id="before")
    fb[0].conn.execute("UPDATE matter SET created_at = created_at - 86400")
    old = filed(fb, over=False)
    says(fb, {"id": "m1", "records": ["r1"]})
    fcall(fb, "matter", {"id": old, "title": "Payment of January"})
    assert things(fb) == [("m1", "Violin lessons", ["r1"])]


def test_a_filings_own_change_leaves_it_the_filings(fb):  # noqa: F811
    old = filed(fb, over=False)
    fcall(fb, "matter", {"id": old, "title": "Payment of January"})
    says(fb, LESSONS)
    assert things(fb) == [(old, "Violin lessons", ["r1"])]


def test_a_closed_one_of_a_filing_is_not_taken(fb):  # noqa: F811
    old = filed(fb, over=False)
    fcall(fb, "matter", {"id": old, "close": True})
    assert says(fb, LESSONS)["id"] != old


def test_a_filing_after_the_person_closed_theirs_makes_its_own(fb):  # noqa: F811
    """What it plans in a closed one would be silent."""
    conn = fb[0].conn
    store(conn, "r1", "owner", "r1.pdf")
    mine = says(fb, LESSONS)["id"]
    says(fb, {"id": mine, "close": True}, run_id="t2")
    filing_run(conn, "r1")
    assert fcall(fb, "matter", {"title": "Payment", "records": ["r1"]})["status"] == "made"


def test_one_that_went_and_leads_nowhere_is_not_there(fb):  # noqa: F811
    old = filed(fb)
    fb[0].conn.execute("UPDATE matter SET state = 'removed'")
    with pytest.raises(ToolRefused, match="no such matter"):
        says(fb, {"id": old}, tool="matters")


def test_a_filing_may_still_note_in_an_older_thing(fb):  # noqa: F811
    says(fb, {"title": "Flat"}, run_id="before")
    fb[0].conn.execute("UPDATE matter SET created_at = created_at - 86400")
    filed(fb, over=False)
    fcall(fb, "matter", {"id": "m1", "notes": "rent paid"})
    assert fb[0].conn.execute("SELECT notes FROM matter WHERE id = 1").fetchone()[0] == "rent paid"


def test_a_filing_after_the_words_makes_no_second(fb):  # noqa: F811
    """The person was quicker than the reading of the paper."""
    conn = fb[0].conn
    store(conn, "r1", "owner", "r1.pdf")
    mine = says(fb, LESSONS)["id"]
    extraction = filing_run(conn, "r1")
    answer = fcall(fb, "matter", {"title": "Payment", "records": ["r1"]})
    assert (answer["status"], answer["id"]) == ("already there", mine)
    assert things(fb) == [(mine, "Violin lessons", ["r1"])]
    assert "this record is in it already" in filing.filing_text(conn, extraction, {"owner": "Alex"}, date(2027, 1, 15))


def test_a_filing_after_private_words_makes_the_familys_own(fb):  # noqa: F811
    store(fb[0].conn, "r1", "owner", "r1.pdf")
    says(fb, LESSONS | {"private": True})
    filing_run(fb[0].conn, "r1")
    assert fcall(fb, "matter", {"title": "Payment", "records": ["r1"]})["status"] == "made"


def test_a_filing_may_make_two_things_of_one_paper(fb):  # noqa: F811
    filed(fb, over=False)
    assert fcall(fb, "matter", {"title": "Trip", "records": ["r1"]})["status"] == "made"
    assert len(things(fb)) == 2


def test_only_the_words_join_never_another_filing(fb):  # noqa: F811
    filed(fb)
    flat = says(fb, {"title": "Flat"}, run_id="t0")["id"]
    store(fb[0].conn, "r2", "owner", "two.pdf")
    filing_run(fb[0].conn, "r2", run_id="fil-2")
    fcall(fb, "matter", {"id": flat, "records": ["r1", "r2"]}, run_id="fil-2")
    assert len(things(fb)) == 2
