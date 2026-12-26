"""#981: a paper explained just after it was sent lies in one thing, the person's, and not in the filing's own too. But
one paper may tell of two things, so the filing's own goes, or takes the name, only when it is plainly the same."""

from datetime import UTC, date

import pytest

from helpers import MEMBER, OWNER
from klepa_core import filing, matters
from klepa_core.host.tools import ToolRefused
from test_filing_turn import fb, fcall, filing_run  # noqa: F401
from test_memory_tools import call
from test_plan_tools import box, mem  # noqa: F401
from test_tools import NOW, issue, store

LESSONS = {"title": "Violin lessons", "records": ["r1"]}
SENT = "2027-01-15T07:55:00Z"  # five minutes ago


def sent(fb, record, *, owner="owner", private=False, received=SENT):  # noqa: F811
    store(fb[0].conn, record, owner, f"{record}.pdf", private=private, received=received)


def filed(fb, record="r1", *, title="Payment", over=True, fresh=True, run_id="fil-1", also=None, notes=None, **paper):  # noqa: F811
    """A thing a filing made for its record, which was sent just now; `also`: what more the filing did, in its turn."""
    conn = fb[0].conn
    sent(fb, record, **paper)
    filing_run(conn, record, fresh=fresh, run_id=run_id)
    made = fcall(fb, "matter", {"title": title, "records": [record]} | ({"notes": notes} if notes else {}), run_id)
    assert made["status"] == "made"
    for tool, params in also or []:
        fcall(fb, tool, {key: made["id"] if value == "it" else value for key, value in params.items()}, run_id)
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
        (f"m{row['id']}", row["title"], sorted(record["id"] for record in matters.records_of(conn, row["id"])))
        for row in conn.execute("SELECT * FROM matter WHERE state = 'open' ORDER BY id")
    ]


def earlier(fb, title="Taxes 2026"):  # noqa: F811
    """A thing of the person's from the day before."""
    made = says(fb, {"title": title}, run_id=f"before-{len(title)}")["id"]
    fb[0].conn.execute("UPDATE matter SET created_at = created_at - 86400 WHERE id = ?", (int(made[1:]),))
    return made


# ---- plainly the same ------------------------------------------------------------------------------------------------
def test_a_new_thing_for_the_record_is_the_filings_own_renamed(fb):  # noqa: F811
    thing = filed(fb)
    answer = says(fb, LESSONS | {"notes": "8 lessons"})
    assert (answer["status"], answer["id"], answer["seen_by"]) == ("made", thing, "the whole family")
    assert "one thing" in answer["note"]
    assert things(fb) == [(thing, "Violin lessons", ["r1"])]
    assert fb[0].conn.execute("SELECT notes FROM matter").fetchone()[0] == "8 lessons"


def test_the_record_named_twice_is_one(fb):  # noqa: F811
    thing = filed(fb)
    assert says(fb, LESSONS | {"records": ["r1", "r1"]})["id"] == thing


def test_a_thing_made_in_the_talk_and_then_given_the_record(fb):  # noqa: F811
    """The model makes it first and links in a second call; the old id, read a call before, leads there."""
    old = filed(fb)
    lessons = says(fb, {"title": "Violin lessons"})["id"]
    answer = says(fb, {"id": lessons, "records": ["r1"]}, run_id="t2")
    assert (answer["status"], "one thing" in answer["note"]) == ("changed", True)
    assert things(fb) == [(lessons, "Violin lessons", ["r1"])]
    planned = says(fb, {"text": "pay", "date": "2027-02-01", "matter": old}, tool="plan", run_id="t3")
    assert planned["matter"] == lessons


def test_ones_own_paper_in_a_private_thing_is_one(fb):  # noqa: F811
    thing = filed(fb, private=True)
    says(fb, LESSONS | {"private": True})
    assert things(fb) == [(thing, "Violin lessons", ["r1"])]


def test_a_filings_own_change_leaves_it_the_filings(fb):  # noqa: F811
    old = filed(fb, also=[("matter", {"id": "it", "title": "Payment of January"})])
    assert things(fb)[0][1] == "Payment of January"
    says(fb, LESSONS)
    assert things(fb) == [(old, "Violin lessons", ["r1"])]


# ---- one paper, two things -------------------------------------------------------------------------------------------
def stays(fb, old, title="Payment", params=LESSONS, who="owner"):  # noqa: F811
    """The person's words about the record make a thing of their own, and the filing's is as it was."""
    before = next(one for one in things(fb) if one[0] == old)
    assert before[1] == title
    answer = says(fb, params, who=who)
    assert (answer["id"] != old, "note" in answer) == (True, False)
    assert before in things(fb)


@pytest.mark.parametrize("fresh", [True, False])
def test_a_paper_filed_into_two_things_leaves_both(fb, fresh):  # noqa: F811
    """The case on a real install (made-up here): one note tells of the boiler and of the fence."""
    boiler = filed(fb, title="Boiler", fresh=fresh, also=[("matter", {"title": "Garden fence", "records": ["r1"]})])
    stays(fb, boiler, "Boiler")
    assert [title for _, title, _ in things(fb)] == ["Boiler", "Garden fence", "Violin lessons"]


def test_two_things_of_which_only_one_has_the_paper(fb):  # noqa: F811
    stays(fb, filed(fb, title="Boiler", also=[("matter", {"title": "Garden fence"})]), "Boiler")


@pytest.mark.parametrize("with_the_paper", [False, True])
def test_a_person_changing_the_second_thing_does_not_make_the_first_the_only_one(fb, with_the_paper):  # noqa: F811
    second = {"title": "Garden fence"} | ({"records": ["r1"]} if with_the_paper else {})
    boiler = filed(fb, title="Boiler", also=[("matter", second)])
    says(fb, {"id": things(fb)[1][0], "notes": "ask the neighbour"}, run_id="t0")
    stays(fb, boiler, "Boiler")


def test_several_papers_put_together_are_gathered(fb):  # noqa: F811
    """ "They are for the tax return": nobody said that the dentist's invoice is the tax return."""
    filed(fb, title="Pharmacy")
    filed(fb, "r2", title="Dentist", run_id="fil-2")
    says(fb, {"title": "Tax return", "records": ["r1", "r2"]})
    assert [title for _, title, _ in things(fb)] == ["Pharmacy", "Dentist", "Tax return"]


def test_one_more_paper_beside_it_is_gathering_too(fb):  # noqa: F811
    old = filed(fb)
    sent(fb, "r0")
    stays(fb, old, params={"title": "Tax return", "records": ["r0", "r1"]})


def test_a_thing_of_the_talk_that_holds_another_paper_gathers(fb):  # noqa: F811
    old = filed(fb)
    sent(fb, "r0")
    made = says(fb, {"title": "Tax return", "records": ["r0"]}, run_id="t0")["id"]
    stays(fb, old, params={"id": made, "records": ["r1"]})


def test_a_paper_that_the_filing_put_into_an_older_thing_too(fb):  # noqa: F811
    flat = earlier(fb, "Flat")
    stays(fb, filed(fb, also=[("matter", {"id": flat, "records": ["r1"]})]))


@pytest.mark.parametrize(
    "item", [{"text": "visit", "date": "2027-02-01"}, {"text": "visit", "date": "2027-02-01", "matter": "m1"}]
)
def test_a_letter_with_a_visit_beside_leaves_the_thing(fb, item):  # noqa: F811
    """What the filing planned lies loose, or in another thing of the family."""
    earlier(fb, "Flat")
    stays(fb, filed(fb, also=[("plan", item)]))


def test_a_paper_put_into_an_older_thing_is_only_gathered_there(fb):  # noqa: F811
    """ "Put it with the taxes too": the filing had that thing to choose, and nobody said the two are one."""
    taxes = earlier(fb)
    lease = filed(fb, title="Lease of the flat")
    stays(fb, lease, "Lease of the flat", {"id": taxes, "records": ["r1"]})
    assert things(fb) == [(taxes, "Taxes 2026", ["r1"]), (lease, "Lease of the flat", ["r1"])]


def test_what_the_catch_up_filed_stays(fb):  # noqa: F811
    stays(fb, filed(fb, fresh=False))


def test_an_imported_record_stays(fb):  # noqa: F811
    old = filed(fb)
    fb[0].conn.execute("UPDATE evidence SET channel = 'vault'")
    stays(fb, old)


@pytest.mark.parametrize("received", ["2027-01-15T06:59:00Z", "2027-01-14T07:55:00Z", "2027-01-15T06:59:00", "?"])
def test_a_paper_not_of_this_talk_stays(fb, received):  # noqa: F811
    stays(fb, filed(fb, received=received))


def test_a_paper_the_other_member_sent_stays(fb):  # noqa: F811
    stays(fb, filed(fb), who="member")


def test_while_the_filing_works_its_thing_stays(fb):  # noqa: F811
    """It may make a second one yet."""
    stays(fb, filed(fb, over=False))


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_a_filing_that_did_not_end_well_leaves_its_thing(fb, state):  # noqa: F811
    old = filed(fb)
    fb[0].conn.execute("UPDATE filing SET state = ?", (state,))
    stays(fb, old)


def test_a_time_without_a_zone_is_utc(fb):  # noqa: F811
    thing = filed(fb, received="2027-01-15T07:55:00")
    assert says(fb, LESSONS)["id"] == thing


def test_with_another_filing_of_it_to_come_it_stays(fb):  # noqa: F811
    old = filed(fb)
    conn = fb[0].conn
    conn.execute("UPDATE extraction SET text_hash = 'before'")  # read anew
    filing_run(conn, "r1", state="queued", run_id="fil-2")
    stays(fb, old)


# ---- what holds more, or is somebody's -------------------------------------------------------------------------------
def test_one_with_notes_stays(fb):  # noqa: F811
    stays(fb, filed(fb, notes="paid by card"))


@pytest.mark.parametrize("dropped", [False, True])
def test_one_with_an_item_stays_also_a_dropped_one(fb, dropped):  # noqa: F811
    """Its reminders, periods and the undo of its drop hang on it."""
    old = filed(fb)
    item = says(fb, {"text": "pay", "date": "2027-02-01", "matter": old}, tool="plan", run_id="t0")["id"]
    if dropped:
        says(fb, {"id": item}, tool="drop", run_id="t1")
    stays(fb, old)


def test_one_with_another_record_stays(fb):  # noqa: F811
    sent(fb, "r2")
    stays(fb, filed(fb, also=[("matter", {"id": "it", "records": ["r2"]})]))


@pytest.mark.parametrize("change", [{"title": "Payment"}, {"notes": ""}, {"close": False}, {"records": ["r1"]}])
def test_one_a_person_touched_stays(fb, change):  # noqa: F811
    old = filed(fb)
    says(fb, {"id": old} | change, run_id="t0")
    stays(fb, old)


def test_one_a_person_made_stays(fb):  # noqa: F811
    sent(fb, "r1")
    stays(fb, says(fb, {"title": "Payment", "records": ["r1"]}, run_id="t0")["id"])


def test_a_closed_one_of_a_filing_is_not_taken(fb):  # noqa: F811
    old = filed(fb, also=[("matter", {"id": "it", "close": True})])
    assert says(fb, LESSONS)["id"] != old


def test_taken_once_the_next_new_thing_is_new(fb):  # noqa: F811
    """They want two after all."""
    filed(fb)
    says(fb, LESSONS)
    says(fb, {"title": "Taxes", "records": ["r1"]}, run_id="t2")
    assert [title for _, title, _ in things(fb)] == ["Violin lessons", "Taxes"]


def test_without_the_record_nothing_is_taken(fb):  # noqa: F811
    stays(fb, filed(fb), params={"title": "Violin lessons"})


def test_a_private_thing_takes_nothing_from_the_family(fb):  # noqa: F811
    stays(fb, filed(fb), params=LESSONS | {"private": True})


def test_a_closed_thing_takes_none_in(fb):  # noqa: F811
    old = filed(fb)
    lessons = says(fb, {"title": "Violin lessons"})["id"]
    says(fb, {"id": lessons, "records": ["r1"], "close": True}, run_id="t2")
    assert things(fb) == [(old, "Payment", ["r1"])]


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


def test_a_refused_call_changes_nothing(fb):  # noqa: F811
    old = filed(fb)
    sent(fb, "r2", private=True)
    with pytest.raises(ToolRefused, match="a family thing takes only family records"):
        says(fb, {"title": "Violin lessons", "records": ["r1", "r2"]})
    assert things(fb) == [(old, "Payment", ["r1"])]


def test_only_a_persons_words_join_never_another_filing(fb):  # noqa: F811
    filed(fb)
    sent(fb, "r2")
    filing_run(fb[0].conn, "r2", run_id="fil-2")
    fcall(fb, "matter", {"title": "Lessons", "records": ["r1"]}, run_id="fil-2")
    assert len(things(fb)) == 2


@pytest.mark.parametrize("leads", [None, 1])
def test_one_that_went_and_leads_nowhere_is_not_there(fb, leads):  # noqa: F811
    old = filed(fb)
    fb[0].conn.execute("UPDATE matter SET state = 'removed', joined_to = ?", (leads,))
    with pytest.raises(ToolRefused, match="no such matter"):
        says(fb, {"id": old}, tool="matters")


# ---- a filing after the words, or beside them ------------------------------------------------------------------------
def test_a_filing_after_the_words_is_told_once_where_the_record_lies(fb):  # noqa: F811
    """The person was quicker than the reading of the paper. It may tell of another thing too, so asked again the filing
    makes it."""
    conn, flat = fb[0].conn, earlier(fb, "Flat")
    sent(fb, "r1")
    mine = says(fb, LESSONS)["id"]
    extraction = filing_run(conn, "r1")
    text = filing.filing_text(conn, extraction, {"owner": "Alex"}, date(2027, 1, 15), UTC)
    assert f"- {mine} Violin lessons (family)\n  this record is in it already" in text
    assert text.count("in it already") == 1
    fcall(fb, "matters", {"id": mine})  # it looks first, notes in another thing, and is refused once
    fcall(fb, "matter", {"id": flat, "notes": "rent paid"})
    with pytest.raises(ToolRefused, match="notes: at most"):
        fcall(fb, "matter", {"title": "Garden fence", "notes": "x" * (matters.NOTES_CHARS + 1), "records": ["r1"]})
    answer = fcall(fb, "matter", {"title": "Garden fence", "records": ["r1"]})
    assert (answer["status"], answer["id"]) == ("already there", mine)
    assert "another thing too, call again" in answer["say"]
    assert things(fb)[1:] == [(mine, "Violin lessons", ["r1"])]
    assert fcall(fb, "matter", {"title": "Garden fence", "records": ["r1"]})["status"] == "made"


def test_a_filing_tried_again_is_not_told_that_its_own_thing_is_the_persons(fb):  # noqa: F811
    filed(fb, over=False)
    conn = fb[0].conn
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) SELECT 'fil-again', boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
        "registered_at, expires_at FROM host_run WHERE run_id = 'fil-1'"
    )
    assert fcall(fb, "matter", {"title": "Trip", "records": ["r1"]}, "fil-again")["status"] == "made"


def test_a_filing_tried_again_is_told_again(fb):  # noqa: F811
    sent(fb, "r1")
    says(fb, LESSONS)
    filing_run(fb[0].conn, "r1")
    fb[0].conn.execute("UPDATE filing SET told_in = 'fil-0'")
    assert fcall(fb, "matter", {"title": "Payment", "records": ["r1"]})["status"] == "already there"


def test_a_filing_tried_again_is_told_of_its_own_thing_that_a_person_named(fb):  # noqa: F811
    old = filed(fb, over=False)
    says(fb, {"id": old, "title": "Violin lessons"})
    answer = fcall(fb, "matter", {"title": "Payment", "records": ["r1"]})
    assert (answer["status"], answer["id"]) == ("already there", old)


def test_a_filing_does_not_name_anew_what_a_person_made_meanwhile(fb):  # noqa: F811
    sent(fb, "r1")
    filing_run(fb[0].conn, "r1")
    mine = says(fb, LESSONS)["id"]
    fcall(fb, "matter", {"id": mine, "title": "Payment"})
    assert things(fb) == [(mine, "Violin lessons", ["r1"])]


def test_the_catch_up_makes_its_things_as_ever(fb):  # noqa: F811
    sent(fb, "r1")
    says(fb, LESSONS)
    filing_run(fb[0].conn, "r1", fresh=False)
    assert fcall(fb, "matter", {"title": "Garden fence", "records": ["r1"]})["status"] == "made"


@pytest.mark.parametrize("more", [{"private": True}, {"close": True}])
def test_a_filing_after_private_words_or_a_closed_thing_makes_its_own(fb, more):  # noqa: F811
    sent(fb, "r1")
    made = says(fb, LESSONS | {key: True for key in more if key == "private"})["id"]
    if "close" in more:  # what it plans in a closed one would be silent
        says(fb, {"id": made, "close": True}, run_id="t2")
    filing_run(fb[0].conn, "r1")
    assert fcall(fb, "matter", {"title": "Payment", "records": ["r1"]})["status"] == "made"


def test_a_filing_may_make_two_things_of_one_paper(fb):  # noqa: F811
    filed(fb, also=[("matter", {"title": "Trip", "records": ["r1"]})])
    assert len(things(fb)) == 2


@pytest.mark.parametrize("again", [False, True])
def test_a_filing_does_not_name_anew_what_a_person_named(fb, again):  # noqa: F811
    """Also when it is tried again later (`queued_at` is then a new one)."""
    old = filed(fb, over=False)
    says(fb, {"id": old, "title": "Violin lessons", "notes": "8 lessons"})
    if again:
        fb[0].conn.execute("UPDATE filing SET queued_at = queued_at + 60")
    sent(fb, "r2")
    fcall(fb, "matter", {"id": old, "title": "Payment", "notes": "paid", "records": ["r2"]})
    assert things(fb) == [(old, "Violin lessons", ["r1", "r2"])]
    assert fb[0].conn.execute("SELECT notes FROM matter").fetchone()[0] == "8 lessons"


def test_another_filing_with_the_old_id_does_not_name_the_other_one(fb):  # noqa: F811
    """Its message was written before the person spoke."""
    old = filed(fb)
    lessons = says(fb, {"title": "Violin lessons"})["id"]
    says(fb, {"id": lessons, "records": ["r1"]}, run_id="t2")
    fb[0].conn.execute("UPDATE matter SET created_at = created_at - 60")
    sent(fb, "r2")
    filing_run(fb[0].conn, "r2", run_id="fil-2")
    fcall(fb, "matter", {"id": old, "title": "Payments", "records": ["r2"]}, run_id="fil-2")
    assert things(fb) == [(lessons, "Violin lessons", ["r1", "r2"])]


def test_a_filing_may_still_note_in_an_older_thing(fb):  # noqa: F811
    flat = earlier(fb, "Flat")
    filed(fb, also=[("matter", {"id": flat, "notes": "rent paid"})])
    assert fb[0].conn.execute("SELECT notes FROM matter WHERE title = 'Flat'").fetchone()[0] == "rent paid"
