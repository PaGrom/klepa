"""#1010: a paper filed silently (the catch-up, a record read again) changes nothing a person said after it came, nor
what a newer paper gave. Nobody is told; the event log keeps that it happened."""

import json
from datetime import date

import pytest

from helpers import OWNER
from klepa_core import db, matters
from klepa_core.host.matter_tools import KEPT
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_filing_turn import BILL, fb, fcall, filing_run  # noqa: F401  (fb is a fixture)
from test_memory_tools import call, turn
from test_plan_tools import ZONE, box, mem  # noqa: F401  (fixtures)
from test_tools import NOW, store

EVENING = [{"days_before": 1, "part": "evening"}]
VISIT = {"text": "dentist", "date": "2027-02-05", "time": "10:00", "todo": False, "remind": EVENING}


def paper(fb, record, received, *, fresh=False):  # noqa: F811
    """A record that came then, and its filing's turn; the run's id."""
    store(fb[0].conn, record, "owner", f"{record}.pdf", received=received)
    return again(fb, record, fresh=fresh)


def again(fb, record, *, fresh=False):  # noqa: F811
    run = f"fil-{record}-{fb[0].conn.execute('SELECT COUNT(*) FROM filing').fetchone()[0]}"
    fb[0].conn.execute("UPDATE extraction SET text_hash = 'h' || id WHERE evidence_id = ?", (record,))
    filing_run(fb[0].conn, record, fresh=fresh, run_id=run)
    return run


def chat(fb, tool, params):  # noqa: F811
    """A person's own words, now."""
    if fb[0].conn.execute("SELECT 1 FROM host_run WHERE run_id = 'run-1'").fetchone() is None:
        turn(fb, OWNER, "run-1", "the dentist and the heating", 10)
    return call(fb, tool, params)


def stood(conn):
    """All of the things and what reminds of them."""
    return (
        [tuple(row) for row in conn.execute("SELECT * FROM item ORDER BY id")],
        [tuple(row) for row in conn.execute("SELECT * FROM reminder ORDER BY id")],
        [tuple(row) for row in conn.execute("SELECT * FROM due_period ORDER BY id")],
        [tuple(row) for row in conn.execute("SELECT * FROM item_done ORDER BY 1, 2")],
    )


def left(conn):
    return [json.loads(row[0]) for row in conn.execute("SELECT data FROM event_log WHERE kind = 'old_paper_left'")]


def nothing_told(conn):
    return conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == 0


OTHERWISE = [
    {"date": "2027-01-28"},
    {"time": "12:00"},
    {"until": "2027-02-07"},
    {"repeat": {"kind": "monthly", "day": 5}},
    {"remind": []},
    {"remind": [{"days_before": 3}]},
    {"todo": True},
    {"text": "the dentist, first floor"},
]


@pytest.mark.parametrize("params", OTHERWISE)
def test_an_old_paper_leaves_a_thing_a_person_made_later(fb, params):  # noqa: F811
    conn = fb[0].conn
    chat(fb, "plan", VISIT)
    before = stood(conn)
    run = paper(fb, "letter", "2026-12-01T10:00:00Z")
    answer = fcall(fb, "plan", {"id": "i1", **params}, run_id=run)
    assert (answer["status"], answer["id"]) == ("kept", "i1")
    assert stood(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM filing_effect").fetchone()[0] == 0
    assert nothing_told(conn)
    assert left(conn) == [{"item": 1, "newer": "person", "what": sorted(params)}]


def test_an_old_paper_leaves_what_a_person_corrected(fb):  # noqa: F811
    """The paper made the thing, the person corrected it in the chat, and the paper is read again."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    chat(fb, "plan", {"id": "i1", "date": "2027-02-08", "remind": [{"days_before": 1, "for": "both"}]})
    before = stood(conn)
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-02-05"}, run_id=again(fb, "letter"))["status"] == "kept"
    assert fcall(fb, "plan", {"id": "i1", "remind": EVENING}, run_id=again(fb, "letter"))["status"] == "kept"
    assert stood(conn) == before


def test_a_paper_read_again_corrects_its_own_day(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    for day in ("2027-02-06", "2027-02-07"):  # as often as it is read
        assert fcall(fb, "plan", {"id": "i1", "date": day}, run_id=again(fb, "letter"))["status"] == "changed"
        assert conn.execute("SELECT on_date FROM item").fetchone()[0] == day
    assert left(conn) == []


def test_the_newer_of_two_papers_gives_the_day_in_whatever_order_they_are_filed(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "second", "2026-12-10T10:00:00Z"))
    first = paper(fb, "first", "2026-12-01T10:00:00Z")
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-01-28"}, run_id=first)["status"] == "kept"
    assert left(conn) == [{"item": 1, "newer": "paper", "what": ["date"]}]
    third = paper(fb, "third", "2026-12-20T10:00:00Z")
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-02-12"}, run_id=third)["status"] == "changed"
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-02-05"}, run_id=again(fb, "second"))["status"] == "kept"
    assert conn.execute("SELECT on_date FROM item").fetchone()[0] == "2027-02-12"


def test_a_paper_sent_just_now_changes_a_thing_as_before(fb):  # noqa: F811
    """Its notice tells of it (#874)."""
    chat(fb, "plan", VISIT)
    run = paper(fb, "letter", "2027-01-15T07:00:00Z", fresh=True)
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-02-12"}, run_id=run)["status"] == "changed"


def test_an_old_paper_still_puts_a_loose_thing_where_it_belongs(fb):  # noqa: F811
    conn = fb[0].conn
    chat(fb, "plan", VISIT)
    matter = matters.new_matter(conn, space_id="shared", title="Teeth", notes="", created_by="owner", now=NOW)
    run = paper(fb, "letter", "2026-12-01T10:00:00Z")
    answer = fcall(fb, "plan", {"id": "i1", "matter": f"m{matter}", "date": "2027-01-28"}, run_id=run)
    assert answer["status"] == "kept"
    assert tuple(conn.execute("SELECT matter_id, on_date FROM item").fetchone()) == (matter, "2027-02-05")


def test_an_old_paper_leaves_a_thing_in_the_matter_a_person_chose(fb):  # noqa: F811
    conn = fb[0].conn
    first, second = (
        matters.new_matter(conn, space_id="shared", title=title, notes="", created_by="owner", now=NOW)
        for title in ("Teeth", "Health")
    )
    fcall(fb, "plan", VISIT | {"matter": f"m{first}"}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    chat(fb, "plan", {"id": "i1", "matter": f"m{second}", "time": "11:00"})
    before = stood(conn)
    answer = fcall(fb, "plan", {"id": "i1", "matter": f"m{first}"}, run_id=again(fb, "letter"))
    assert answer["status"] == "kept"
    assert stood(conn) == before
    assert left(conn) == [{"item": 1, "newer": "person", "what": ["matter"]}]


@pytest.mark.parametrize("params", [{"in_summary": False}, {"kind": "event"}, {"text": "dentist"}])
def test_a_newer_paper_that_gave_no_day_leaves_it_to_an_older_one(fb, params):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "first", "2026-12-01T10:00:00Z"))
    came = conn.execute("SELECT paper_at FROM item").fetchone()[0]
    fcall(fb, "plan", {"id": "i1", **params}, run_id=paper(fb, "third", "2026-12-20T10:00:00Z"))
    assert conn.execute("SELECT paper_at FROM item").fetchone()[0] == came
    second = paper(fb, "second", "2026-12-10T10:00:00Z")
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-02-08"}, run_id=second)["status"] == "changed"


def test_a_newer_paper_that_gave_the_same_day_holds_it(fb):  # noqa: F811
    fcall(fb, "plan", VISIT, run_id=paper(fb, "first", "2026-12-01T10:00:00Z"))
    fcall(fb, "plan", {"id": "i1", "date": VISIT["date"]}, run_id=paper(fb, "third", "2026-12-20T10:00:00Z"))
    second = paper(fb, "second", "2026-12-10T10:00:00Z")
    assert fcall(fb, "plan", {"id": "i1", "date": "2027-02-08"}, run_id=second)["status"] == "kept"


# ---- paid or not ----------------------------------------------------------------------------------------------------


def bill(fb, received="2027-01-02T10:00:00Z", *, fresh=False):  # noqa: F811
    """The heating bill, made by its paper, with January's period; the period's id."""
    run = paper(fb, "bill", received, fresh=fresh)
    return fcall(fb, "plan", BILL | {"period": {"due_on": "2027-01-20", "label": "January"}}, run_id=run)["period"][
        "row"
    ]


def paid(conn):
    return [row[0] for row in conn.execute("SELECT occurrence FROM item_done")]


def test_a_receipt_filed_after_its_bill_closes_it(fb):  # noqa: F811
    """Both wait for the catch-up: the bill's thing is made after the receipt came, by a paper from before it."""
    row = bill(fb)
    run = paper(fb, "receipt", "2027-01-05T10:00:00Z")
    assert fcall(fb, "done", {"id": "i1", "row": row}, run_id=run)["status"] == "done"
    assert paid(fb[0].conn) == ["2027-01-20"]


def test_a_receipt_closes_the_month_it_pays_when_a_later_bill_is_filed_already(fb):  # noqa: F811
    row = bill(fb)
    fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-02-20"}},
          run_id=paper(fb, "february", "2027-01-12T10:00:00Z"))  # fmt: skip
    run = paper(fb, "receipt", "2027-01-05T10:00:00Z")
    assert fcall(fb, "done", {"id": "i1", "row": row}, run_id=run)["status"] == "done"


def test_an_old_receipt_closes_nothing_a_person_opened_again(fb):  # noqa: F811
    conn = fb[0].conn
    row = bill(fb)
    receipt = paper(fb, "receipt", "2027-01-05T10:00:00Z")
    fcall(fb, "done", {"id": "i1", "row": row}, run_id=receipt)
    chat(fb, "done", {"id": "i1", "undo": True})
    assert paid(conn) == []
    before = stood(conn)
    run = again(fb, "receipt")
    assert fcall(fb, "done", {"id": "i1", "row": row}, run_id=run)["status"] == "kept"
    question = {"item": "i1", "row": row, "question": "Paid 3 202 RSD: is it January?"}
    assert fcall(fb, "ask_payment", question, run_id=run)["status"].startswith("not asked")
    assert stood(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM payment_question").fetchone()[0] == 0
    assert nothing_told(conn)
    assert left(conn) == [{"item": 1, "newer": "person", "what": ["done"]}]


@pytest.mark.parametrize(
    "params", [{"text": "pay the heating of the flat"}, {"matter": "m1"}, {"in_summary": True}, {"date": "2027-01-20"}]
)
def test_a_new_name_or_place_does_not_stop_a_receipt(fb, params):  # noqa: F811
    """Else a person is reminded of what they have paid: only when it is, when it reminds and whom is theirs."""
    conn = fb[0].conn
    row = bill(fb)
    matters.new_matter(conn, space_id="shared", title="Flat", notes="", created_by="owner", now=NOW)
    assert chat(fb, "plan", {"id": "i1", **params})["status"] == "changed"
    assert person_at(conn) is None
    run = paper(fb, "receipt", "2027-01-05T10:00:00Z")
    assert fcall(fb, "done", {"id": "i1", "row": row}, run_id=run)["status"] == "done"


@pytest.mark.parametrize("fresh", [False, True])
def test_a_familys_paper_shows_no_private_thing_to_the_family(fb, fresh):  # noqa: F811
    """Whenever it came: who may see a thing is the person's to say."""
    conn = fb[0].conn
    family = matters.new_matter(conn, space_id="shared", title="Teeth", notes="", created_by="owner", now=NOW)
    own = matters.new_matter(conn, space_id="personal:owner", title="Mine", notes="", created_by="owner", now=NOW)
    chat(fb, "plan", VISIT | {"matter": f"m{own}"})
    run = paper(fb, "letter", "2027-01-20T10:00:00Z", fresh=fresh)
    with pytest.raises(ToolRefused, match="private"):
        fcall(fb, "plan", {"id": "i1", "matter": f"m{family}"}, run_id=run)
    assert tuple(conn.execute("SELECT matter_id, space_id FROM item").fetchone()) == (own, "personal:owner")


def test_the_name_and_the_matter_a_person_gave_stay_and_the_rest_is_the_papers(fb):  # noqa: F811
    conn = fb[0].conn
    first, second = (
        matters.new_matter(conn, space_id="shared", title=title, notes="", created_by="owner", now=NOW)
        for title in ("Teeth", "Health")
    )
    fcall(fb, "plan", VISIT | {"matter": f"m{first}"}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    chat(fb, "plan", {"id": "i1", "text": "Doctor Petrovic"})
    chat(fb, "plan", {"id": "i1", "matter": f"m{second}"})
    before = stood(conn)
    run = again(fb, "letter")
    old = {"id": "i1", "text": "dentist, room 4", "matter": f"m{first}"}
    assert fcall(fb, "plan", old, run_id=run)["status"] == "kept"
    assert stood(conn) == before
    answer = fcall(fb, "plan", old | {"date": "2027-02-06"}, run_id=run)
    assert (answer["status"], answer["left"]) == ("changed", ["matter", "text"])
    assert tuple(conn.execute("SELECT text, matter_id, on_date FROM item").fetchone()) == (
        "Doctor Petrovic", second, "2027-02-06",
    )  # fmt: skip
    assert left(conn) == [{"item": 1, "newer": "person", "what": ["matter", "text"]}] * 2
    newer = paper(fb, "newer", "2027-01-20T10:00:00Z")
    assert fcall(fb, "plan", {"id": "i1", "text": "dentist, room 4"}, run_id=newer)["status"] == "changed"
    assert conn.execute("SELECT text FROM item").fetchone()[0] == "dentist, room 4"


@pytest.mark.parametrize("params", [
    {"text": "the dentist, first floor", "date": "2027-02-08"}, {"time": "11:00"}, {"until": "2027-02-06"},
    {"repeat": {"kind": "monthly", "day": 5}}, {"remind": []}, {"remind": [{"days_before": 1, "for": "both"}]},
])  # fmt: skip
def test_when_it_is_and_whom_it_reminds_is_a_persons_change(fb, params):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    assert chat(fb, "plan", {"id": "i1", **params})["status"] == "changed"
    assert person_at(conn) == NOW


def test_a_person_who_paid_one_month_does_not_stop_the_receipt_of_another(fb):  # noqa: F811
    conn = fb[0].conn
    january = bill(fb)
    february = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-02-20"}},
                     run_id=paper(fb, "february", "2027-01-12T10:00:00Z"))["period"]["row"]  # fmt: skip
    chat(fb, "done", {"id": "i1", "row": january})
    run = paper(fb, "receipt", "2027-01-13T10:00:00Z")
    assert fcall(fb, "done", {"id": "i1", "row": february}, run_id=run)["status"] == "done"
    assert paid(conn) == ["2027-01-20", "2027-02-20"]


def test_an_old_receipt_of_a_month_that_is_paid_is_still_its_proof(fb):  # noqa: F811
    conn = fb[0].conn
    row = bill(fb)
    chat(fb, "done", {"id": "i1", "row": row})
    chat(fb, "plan", {"id": "i1", "text": "pay the heating of the flat"})
    run = paper(fb, "receipt", "2027-01-05T10:00:00Z")
    assert fcall(fb, "done", {"id": "i1", "row": row}, run_id=run)["status"] == "already done"
    assert conn.execute("SELECT evidence FROM item_done").fetchone()[0] == "receipt"


def test_an_old_bill_moves_no_due_day_said_later_and_still_adds_its_own_month(fb):  # noqa: F811
    conn = fb[0].conn
    bill(fb)
    chat(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-25"}})
    before = stood(conn)
    run = again(fb, "bill")
    answer = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-20"}}, run_id=run)
    assert answer["period"]["status"] == "kept"
    assert stood(conn) == before
    assert left(conn) == [{"item": 1, "newer": "person", "what": ["period"]}]
    other = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-02-20"}}, run_id=run)
    assert other["period"]["status"] in ("adopted", "added")


def test_an_older_bill_does_not_move_the_due_day_a_newer_one_gave(fb):  # noqa: F811
    conn = fb[0].conn
    bill(fb, "2027-01-10T10:00:00Z")
    run = paper(fb, "forecast", "2027-01-02T10:00:00Z")
    answer = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-18"}}, run_id=run)
    assert answer["period"]["status"] == "kept"
    assert conn.execute("SELECT due_on FROM due_period ORDER BY id").fetchone()[0] == "2027-01-20"
    newer = paper(fb, "reminder", "2027-01-12T10:00:00Z")
    answer = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-22"}}, run_id=newer)
    assert answer["period"]["status"] == "adopted"


def test_an_old_paper_opens_nothing_again(fb):  # noqa: F811
    """The person said that it is paid; the paper read again would make them pay twice (the review of #1011)."""
    conn = fb[0].conn
    row = bill(fb)
    chat(fb, "done", {"id": "i1", "row": row})
    once = chat(fb, "plan", {"text": "tax return", "date": "2027-01-30", "todo": True})["id"]
    chat(fb, "done", {"id": once})
    for person_changed_it in (False, True):
        if person_changed_it:
            chat(fb, "plan", {"id": "i1", "text": "pay the heating of the flat"})
        before = stood(conn)
        run = again(fb, "bill")
        for which in ({"id": "i1", "row": row}, {"id": once, "date": "2027-01-30"}):
            with pytest.raises(ToolRefused, match="opens nothing"):
                fcall(fb, "done", which | {"undo": True}, run_id=run)
        assert stood(conn) == before


def test_an_old_paper_takes_back_its_own_mark_and_that_is_no_persons_change(fb):  # noqa: F811
    conn = fb[0].conn
    row = bill(fb)
    run = paper(fb, "receipt", "2027-01-05T10:00:00Z")
    fcall(fb, "done", {"id": "i1", "row": row}, run_id=run)
    assert fcall(fb, "done", {"id": "i1", "row": row, "undo": True}, run_id=run)["status"] == "open"
    assert paid(conn) == []
    assert person_at(conn) is None


def test_a_mark_that_is_not_this_filings_own_stays(fb):  # noqa: F811
    """A thing of every day has no periods; and a filing that runs again keeps what it did the first time."""
    conn = fb[0].conn
    run = paper(fb, "course", "2027-01-02T10:00:00Z")
    drops = fcall(fb, "plan", {"text": "eye drops", "date": "2027-01-15", "todo": True, "kind": "task",
                               "repeat": {"kind": "daily"}}, run_id=run)["id"]  # fmt: skip
    conn.execute(
        "INSERT INTO item_done(item_id, occurrence, done_by, done_at) VALUES (1, '2027-01-15', 'klepa:owner', 1)"
    )
    fcall(fb, "done", {"id": drops, "date": "2027-01-16"}, run_id=run)
    with pytest.raises(ToolRefused, match="opens nothing"):
        fcall(fb, "done", {"id": drops, "date": "2027-01-15", "undo": True}, run_id=run)
    conn.execute(  # opened by the person, and marked by them: the paper is its proof since
        "UPDATE item_done SET done_at = done_at + 60 WHERE occurrence = '2027-01-16'"
    )
    with pytest.raises(ToolRefused, match="opens nothing"):
        fcall(fb, "done", {"id": drops, "date": "2027-01-16", "undo": True}, run_id=run)
    assert paid(conn) == ["2027-01-15", "2027-01-16"]


def test_two_bills_of_one_paper_are_both_kept(fb):  # noqa: F811
    """The first of them is given by this very filing, which is no reason to leave the second out."""
    chat(fb, "plan", {"text": "electricity", "date": "2027-01-20", "todo": True, "kind": "due", "nudge": True,
                      "repeat": {"kind": "monthly", "day": 20}})  # fmt: skip
    run = paper(fb, "bill", "2027-01-02T10:00:00Z")
    given = [
        fcall(fb, "plan", {"id": "i1", "period": period}, run_id=run)["period"]["status"]
        for period in ({"due_on": "2027-01-20"}, {"due_on": "2027-01-28", "new": True})
    ]
    assert "kept" not in given
    assert [row[0] for row in fb[0].conn.execute("SELECT due_on FROM due_period WHERE due_on < '2027-02-01'")] == [
        "2027-01-20", "2027-01-28",
    ]  # fmt: skip
    chat(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-24"}})
    fb[0].conn.execute("UPDATE filing SET started_at = ?", (NOW + 60,))  # the same filing runs again
    again_given = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-20", "new": True}}, run_id=run)
    assert again_given["period"]["status"] == "kept"


def test_the_same_bill_read_again_is_no_second_bill(fb):  # noqa: F811
    """`new` says that it is another one; the month it gave itself stands on the day a person said."""
    conn = fb[0].conn
    bill(fb)
    chat(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-25"}})
    before = stood(conn)
    run = again(fb, "bill")
    answer = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-20", "new": True}}, run_id=run)
    assert answer["period"]["status"] == "kept"
    assert stood(conn) == before
    second = paper(fb, "second", "2027-01-03T10:00:00Z")  # another paper's is another bill
    answer = fcall(fb, "plan", {"id": "i1", "period": {"due_on": "2027-01-20", "new": True}}, run_id=second)
    assert answer["period"]["status"] == "added"


# ---- made anew (#1013) ----------------------------------------------------------------------------------------------


def ways(conn):
    return [tuple(row) for row in conn.execute("SELECT text, on_date, state FROM item ORDER BY id")]


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize(
    ("tool", "change"),
    [
        ("plan", {"date": "2027-02-12"}),
        ("drop", {}),
        ("done", {}),
    ],
)
def test_a_paper_read_again_makes_no_second_thing(fb, fresh, tool, change):  # noqa: F811
    """Its filing names no id, as when it made the thing."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT | {"todo": True}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=fresh))
    chat(fb, tool, {"id": "i1", **change})
    before = stood(conn)
    for _ in range(2):  # as often as it is read
        answer = fcall(fb, "plan", VISIT | {"todo": True}, run_id=again(fb, "letter"))
        assert answer["status"] == "kept"
        assert ("id" in answer) == (tool == "plan")  # no other call can name a thing that is not open
    assert stood(conn) == before
    assert left(conn) == [{"item": 1, "newer": "person", "what": ["date", "remind", "text", "time", "todo"]}] * 2


def test_nor_one_of_a_day_that_a_newer_paper_moved(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    fcall(fb, "plan", {"id": "i1", "date": "2027-02-12"}, run_id=paper(fb, "second", "2026-12-10T10:00:00Z"))
    assert fcall(fb, "plan", VISIT, run_id=again(fb, "letter"))["status"] == "kept"
    assert ways(conn) == [("dentist", "2027-02-12", "open")]
    assert left(conn)[0]["newer"] == "paper"


@pytest.mark.parametrize("same_filing", [True, False])
def test_the_day_a_paper_gave_last_is_its_day(fb, same_filing):  # noqa: F811
    """It corrected itself, and then a person moved the thing."""
    conn = fb[0].conn
    run = paper(fb, "letter", "2026-12-01T10:00:00Z")
    fcall(fb, "plan", VISIT, run_id=run)
    fcall(fb, "plan", {"id": "i1", "date": "2027-02-06"}, run_id=run if same_filing else again(fb, "letter"))
    for day in ("2027-02-12", "2027-02-19"):
        chat(fb, "plan", {"id": "i1", "date": day})
    answer = fcall(fb, "plan", VISIT | {"date": "2027-02-06"}, run_id=again(fb, "letter"))
    assert answer["status"] == "kept"
    assert ways(conn) == [("dentist", "2027-02-19", "open")]


def test_a_thing_a_paper_only_moved_is_not_made_anew_by_it(fb):  # noqa: F811
    conn = fb[0].conn
    chat(fb, "plan", VISIT)
    run = paper(fb, "letter", "2027-01-15T07:00:00Z", fresh=True)
    fcall(fb, "plan", {"id": "i1", "date": "2027-02-12"}, run_id=run)
    chat(fb, "plan", {"id": "i1", "date": "2027-02-19"})
    assert fcall(fb, "plan", VISIT | {"date": "2027-02-12"}, run_id=again(fb, "letter"))["status"] == "kept"
    assert ways(conn) == [("dentist", "2027-02-19", "open")]


def test_an_undated_thing_that_got_a_day_is_not_made_anew(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", {"text": "dentist"}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "plan", {"id": "i1", "date": "2027-02-12"})
    assert fcall(fb, "plan", {"text": "dentist"}, run_id=again(fb, "letter"))["status"] == "kept"
    assert ways(conn) == [("dentist", "2027-02-12", "open")]


@pytest.mark.parametrize(("tool", "change"), [("plan", {"date": "2027-02-12"}), ("drop", {})])
def test_a_second_visit_of_the_name_that_the_paper_missed_is_added(fb, tool, change):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, tool, {"id": "i1", **change})
    other = VISIT | {"date": "2027-03-05"}
    assert fcall(fb, "plan", other, run_id=again(fb, "letter"))["status"] == "planned"
    assert ways(conn)[1] == ("dentist", "2027-03-05", "open")


def test_a_bill_read_again_is_no_second_bill_and_its_month_stays(fb):  # noqa: F811
    conn = fb[0].conn
    bill(fb)
    chat(fb, "plan", {"id": "i1", "date": "2027-01-25"})
    before = stood(conn)
    again_given = BILL | {"period": {"due_on": "2027-01-20", "label": "January"}}
    answer = fcall(fb, "plan", again_given, run_id=again(fb, "bill"))
    assert (answer["status"], answer["id"]) == ("kept", "i1")
    assert stood(conn) == before


@pytest.mark.parametrize(
    ("tool", "change"),
    [
        ("drop", {}),
        ("done", {}),
        ("plan", {"time": "12:00"}),
        ("plan", {"date": "2027-02-12"}),
        ("plan", {"remind": []}),
    ],
)
def test_a_second_visit_of_one_day_is_added_as_the_answer_says(fb, tool, change):  # noqa: F811
    """The answer names the hour the paper gave, not a person's, and how to add another one."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT | {"todo": True}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, tool, {"id": "i1", **change})
    second, run = VISIT | {"time": "15:00"}, again(fb, "letter")
    answer = fcall(fb, "plan", second, run_id=run)
    assert answer["status"] == "kept"
    now = {"date": " (now on 2027-02-12 at 10:00)", "time": " (now on 2027-02-05 at 12:00)"}
    assert f"before: 2027-02-05 at 10:00{now.get(next(iter(change), ''), '')}. " in answer["say"]
    assert "again: true" in answer["say"]
    assert "make no second one" not in answer["say"]
    assert fcall(fb, "plan", second | {"again": True}, run_id=run)["status"] == "planned"
    assert len(ways(conn)) == 2


@pytest.mark.parametrize("tool", ["done", "drop"])
def test_a_better_reading_of_the_day_a_person_corrected_makes_nothing(fb, tool):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT | {"todo": True}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "plan", {"id": "i1", "date": "2027-02-12", "time": "12:00"})
    chat(fb, tool, {"id": "i1"})
    better = VISIT | {"date": "2027-02-12", "time": "12:00"}
    assert fcall(fb, "plan", better, run_id=again(fb, "letter"))["say"] == KEPT
    answer = fcall(fb, "plan", better | {"time": "16:00"}, run_id=again(fb, "letter"))  # another one, perhaps
    assert "before: 2027-02-05 at 10:00 (now on 2027-02-12 at 12:00). " in answer["say"]
    assert len(ways(conn)) == 1


def follows(fb, plan):  # noqa: F811
    """A new reading, whose filing does what the answer offers."""
    run = again(fb, "letter")
    answer = fcall(fb, "plan", plan, run_id=run)
    if answer["status"] == "kept" and "again: true" in answer["say"]:
        answer = fcall(fb, "plan", plan | {"again": True}, run_id=run)
    return answer["status"]


@pytest.mark.parametrize("missed", [True, False])
@pytest.mark.parametrize("both", [True, False])
def test_two_visits_of_one_day_stay_two_however_often_the_paper_is_read(fb, missed, both):  # noqa: F811
    """One of them is dropped, or both. `missed`: the first reading did not see the second."""
    conn = fb[0].conn
    second, run = VISIT | {"time": "15:00"}, paper(fb, "letter", "2026-12-01T10:00:00Z")
    fcall(fb, "plan", VISIT, run_id=run)
    if not missed:
        fcall(fb, "plan", second | {"again": True}, run_id=run)
    chat(fb, "drop", {"id": "i1"})
    if missed:
        assert follows(fb, second) == "planned"
    if both:
        chat(fb, "drop", {"id": "i2"})
    before = ways(conn)
    for _ in range(3):
        assert follows(fb, VISIT) == "kept"
        assert follows(fb, second) == ("kept" if both else "already there")
        assert fcall(fb, "plan", VISIT | {"again": True}, run_id=again(fb, "letter"))["say"] == KEPT
    assert ways(conn) == before
    assert len(before) == 2


@pytest.mark.parametrize(("tool", "change"), [("drop", {}), ("plan", {"date": "2027-01-25"})])
def test_a_repeat_is_known_by_any_of_its_days(fb, tool, change):  # noqa: F811
    conn = fb[0].conn
    bill(fb)
    chat(fb, tool, {"id": "i1", **change})
    answer = fcall(fb, "plan", BILL | {"date": "2027-02-20"}, run_id=again(fb, "bill"))
    assert answer["say"] == KEPT
    assert len(ways(conn)) == 1


SWIMS = {"text": "swimming", "date": "2027-02-02", "time": "17:00", "todo": False,
         "repeat": {"kind": "weekly", "weekdays": ["tue"]}}  # fmt: skip


@pytest.mark.parametrize("other", [
    {"date": "2027-02-04", "time": "18:00", "repeat": {"kind": "weekly", "weekdays": ["thu"]}},
    {"date": "2027-02-04", "repeat": {"kind": "weekly", "weekdays": ["thu"]}},
    {"date": "2027-03-02", "repeat": {"kind": "monthly", "day": 2}},  # a Tuesday, but no weekly repeat
    {"date": "2027-02-09", "repeat": None},  # one day of it by itself
])  # fmt: skip
def test_another_repeat_of_the_name_is_added(fb, other):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", SWIMS, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "drop", {"id": "i1"})
    another = {key: value for key, value in (SWIMS | other).items() if value is not None}
    assert fcall(fb, "plan", another, run_id=again(fb, "letter"))["status"] == "planned"
    assert len(ways(conn)) == 2


@pytest.mark.parametrize(("tool", "change"), [("drop", {}), ("plan", {"remind": []})])
def test_the_next_term_of_a_repeat_that_ended_is_added(fb, tool, change):  # noqa: F811
    """A term, or a course of a medicine: the same days and hour, later on."""
    conn = fb[0].conn
    term = SWIMS | {"until": "2027-03-30", "remind": EVENING}
    fcall(fb, "plan", term, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, tool, {"id": "i1", **change})
    assert fcall(fb, "plan", term | {"date": "2027-03-30"}, run_id=again(fb, "letter"))["say"] == KEPT  # its last day
    following = SWIMS | {"date": "2027-04-13", "until": "2027-06-29"}
    assert fcall(fb, "plan", following, run_id=again(fb, "letter"))["status"] == "planned"
    assert len(ways(conn)) == 2


def test_a_part_of_the_day_is_no_hour(fb):  # noqa: F811
    morning = {"text": "dentist", "date": "2027-02-05", "part": "morning"}
    fcall(fb, "plan", morning, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "drop", {"id": "i1"})
    assert fcall(fb, "plan", morning, run_id=again(fb, "letter"))["say"] == KEPT


def test_where_a_thing_is_that_is_private_by_now_is_not_told(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT | {"remind": []}, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "plan", {"id": "i1", "date": "2027-02-12"})
    conn.execute("UPDATE item SET space_id = 'personal:member', created_by = 'member'")
    answer = fcall(fb, "plan", VISIT | {"time": "15:00"}, run_id=again(fb, "letter"))
    assert "before: 2027-02-05 at 10:00. " in answer["say"]


def test_another_bill_of_the_name_gets_its_own_month(fb):  # noqa: F811
    conn = fb[0].conn
    bill(fb)
    chat(fb, "plan", {"id": "i1", "date": "2027-01-25"})
    first = conn.execute("SELECT * FROM due_period WHERE item_id = 1 ORDER BY id").fetchall()
    other = BILL | {"date": "2027-02-28", "repeat": {"kind": "monthly", "day": 28}, "period": {"due_on": "2027-02-28"}}
    assert fcall(fb, "plan", other, run_id=again(fb, "bill"))["status"] == "planned"
    assert [tuple(row) for row in conn.execute("SELECT * FROM due_period WHERE item_id = 1 ORDER BY id")] == [
        tuple(row) for row in first
    ]


def test_an_hour_the_filing_corrects_does_not_take_a_persons_day_for_its_papers(fb):  # noqa: F811
    conn = fb[0].conn
    run = paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True)
    fcall(fb, "plan", VISIT, run_id=run)
    chat(fb, "plan", {"id": "i1", "date": "2027-02-12"})
    fcall(fb, "plan", {"id": "i1", "time": "11:00"}, run_id=run)  # the same filing goes on
    chat(fb, "plan", {"id": "i1", "date": "2027-02-19", "time": "12:00"})
    assert fcall(fb, "plan", VISIT | {"time": "11:00"}, run_id=again(fb, "letter"))["say"] == KEPT
    assert ways(conn) == [("dentist", "2027-02-19", "open")]


def test_a_paper_that_changed_only_the_hour_gave_no_day(fb):  # noqa: F811
    """The day was a person's; the paper's own visit on it is another one."""
    conn = fb[0].conn
    chat(fb, "plan", VISIT)
    run = paper(fb, "letter", "2027-01-15T07:00:00Z", fresh=True)
    fcall(fb, "plan", {"id": "i1", "time": "11:00"}, run_id=run)
    chat(fb, "plan", {"id": "i1", "date": "2027-02-12"})
    assert fcall(fb, "plan", VISIT, run_id=again(fb, "letter"))["status"] == "planned"
    assert len(ways(conn)) == 2


def test_a_thing_that_is_private_by_now_is_not_named_and_gets_no_month(fb):  # noqa: F811
    conn = fb[0].conn
    bill(fb)
    conn.execute("UPDATE item SET space_id = 'personal:member', created_by = 'member', person_at = ?", (NOW,))
    before = stood(conn)
    given = BILL | {"period": {"due_on": "2027-03-20", "label": "March"}}
    answer = fcall(fb, "plan", given, run_id=again(fb, "bill"))
    assert answer["status"] == "kept"
    assert "id" not in answer
    assert stood(conn) == before


def test_the_day_is_kept_when_a_fact_takes_the_thing_along(fb):  # noqa: F811
    """`bind_fact`: the day of the fact its reminder is bound to."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    matters._moves(conn, 1, "on_date", "2027-02-05")
    assert conn.execute("SELECT line FROM filing_effect").fetchone()[0] is None  # the day it has already
    matters.bind_fact(conn, 1, "visit", 1)  # no such fact: its reminder's own day
    assert conn.execute("SELECT line FROM filing_effect").fetchone()[0] == "2027-02-05 10:00"


def test_a_thing_nobody_changed_is_there_already(fb):  # noqa: F811
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    assert fcall(fb, "plan", VISIT, run_id=again(fb, "letter"))["status"] == "already there"


def test_the_day_is_kept_however_it_moves(fb):  # noqa: F811
    """`follow_move`: its reminder itself was moved."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    conn.execute("UPDATE reminder SET start_date = '2027-02-11'")
    matters.follow_move(conn, 1)
    matters.by_person(conn, 1, NOW)
    assert ways(conn) == [("dentist", "2027-02-12", "open")]
    assert fcall(fb, "plan", VISIT, run_id=again(fb, "letter"))["status"] == "kept"


def test_another_papers_thing_or_another_name_is_added(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "drop", {"id": "i1"})
    other = paper(fb, "second", "2026-12-10T10:00:00Z")
    assert fcall(fb, "plan", VISIT, run_id=other)["status"] == "planned"
    assert fcall(fb, "plan", VISIT | {"text": "x-ray"}, run_id=again(fb, "letter"))["status"] == "planned"
    assert [state for *_, state in ways(conn)] == ["cancelled", "open", "open"]


def test_a_paper_sent_just_now_makes_a_dropped_thing_anew(fb):  # noqa: F811
    """Its notice tells of it, with "Not needed"."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z"))
    chat(fb, "drop", {"id": "i1"})
    assert fcall(fb, "plan", VISIT, run_id=again(fb, "letter", fresh=True))["status"] == "planned"
    assert [state for *_, state in ways(conn)] == ["cancelled", "open"]


# ---- who changed it --------------------------------------------------------------------------------------------------


def person_at(conn, item=1):
    return conn.execute("SELECT person_at FROM item WHERE id = ?", (item,)).fetchone()[0]


def test_a_dropped_thing_brought_back_is_a_persons_change(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    assert person_at(conn) is None
    chat(fb, "drop", {"id": "i1"})
    assert person_at(conn) == NOW
    conn.execute("UPDATE item SET person_at = NULL")
    chat(fb, "drop", {"id": "i1", "undo": True})
    assert person_at(conn) == NOW


def test_a_one_off_a_person_pressed_done_is_changed_by_them_and_a_month_is_not(fb):  # noqa: F811
    conn = fb[0].conn
    once = matters.new_item(conn, space_id="shared", created_by="owner", text="tax", on_date=date(2027, 1, 20),
                            rule=None, todo=True, now=NOW, source="document")  # fmt: skip
    month = matters.new_item(conn, space_id="shared", created_by="owner", text="gas", on_date=date(2027, 1, 20),
                             rule=Rule("monthly", day=20), todo=True, now=NOW, source="document")  # fmt: skip
    for item in (once, month):
        matters.close(conn, item, "2027-01-20", "owner", NOW + 5)
    assert (person_at(conn, once), person_at(conn, month)) == (NOW + 5, None)


def test_one_reminder_more_for_a_thing_is_a_persons_change(fb):  # noqa: F811
    """No field of the thing itself changes with it."""
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    fb[0].reminders.ask("owner", OWNER, None, {
        "recipients": ["owner"], "text": "dentist", "rule": Rule("once").to_json(), "start": "2027-02-05",
        "at": "08:30", "exact": True, "night_ok": False, "private": False, "item": 1, "days_before": 0,
        "first": "2027-02-05T08:30:00+01:00",
    })  # fmt: skip
    button = conn.execute("SELECT * FROM button_action").fetchone()
    assert person_at(conn) is None
    assert fb[0].reminders.pressed(button, "owner")
    assert conn.execute("SELECT COUNT(*) FROM reminder WHERE item_id = 1").fetchone()[0] == 2
    assert person_at(conn) == NOW


def test_reminders_taken_off_by_a_press_are_a_persons_change(fb):  # noqa: F811
    conn = fb[0].conn
    fcall(fb, "plan", VISIT, run_id=paper(fb, "letter", "2026-12-01T10:00:00Z", fresh=True))
    fb[0].reminders.take_off("owner", 1, keep=())
    assert person_at(conn) == NOW


# ---- things from before ----------------------------------------------------------------------------------------------


def test_v61_takes_whatever_may_be_a_persons_for_a_persons(tmp_path, monkeypatch, make_config):
    conn = db.connect(tmp_path / "core.db")
    with monkeypatch.context() as older:
        older.setattr(db, "_v61", lambda conn: None)
        older.setattr(db, "_v62", lambda conn: None)
        older.setattr(db, "_v63", lambda conn: None)
        older.setattr(db, "_v64", lambda conn: None)
        older.setattr(db, "_v65", lambda conn: None)
        older.setattr(db, "_v66", lambda conn: None)
        older.setattr(db, "_v67", lambda conn: None)
        older.setattr(db, "_v68", lambda conn: None)
        older.setattr(db, "_v69", lambda conn: None)
        older.setattr(db, "_v70", lambda conn: None)
        older.setattr(db, "_v71", lambda conn: None)
        older.setattr(db, "_v72", lambda conn: None)
        older.setattr(db, "_v73", lambda conn: None)
        older.setattr(db, "_v74", lambda conn: None)
        older.setattr(db, "_v75", lambda conn: None)
        assert db.migrate(conn) == 75
    db.seed(conn, make_config())
    for record, received in (("jan", "2027-01-02T10:00:00Z"), ("feb", "2027-02-02T10:00:00.500+00:00"), ("odd", "?")):
        store(conn, record, "owner", record, received=received)

    def thing(text, source, *, changed=None, state="open", rule=None):
        return conn.execute(
            "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, source, created_at, updated_at) "
            "VALUES ('shared', 'owner', ?, '2027-03-01', ?, 1, ?, ?, 1000, ?)",
            (text, None if rule is None else rule.to_json(), state, source, changed or 1000),
        ).lastrowid

    def filed(item, record, kind="added"):
        extraction = conn.execute(
            "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, ?, 'shared', "
            "'done', 1)",
            (record, f"h{item}"),
        ).lastrowid
        conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, 0, 'done', 1)",
            (extraction, record),
        )
        conn.execute(
            "INSERT INTO filing_effect(filing_id, kind, item_id, created_at) VALUES (?, ?, ?, 1)",
            (extraction, kind, item),
        )

    def reminder(item, created, state="active"):
        conn.execute(
            "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
            "state, created_at, fired_until, item_id) VALUES ('shared', 'owner', '[\"owner\"]', 't', '{}', "
            "'2027-03-01', '09:00', 0, 0, ?, ?, 1, ?)",
            (state, created, item),
        )

    monthly = Rule("monthly", day=1)
    things = {
        "a person's": thing("a", "person"),
        "a person's, changed": thing("b", "person", changed=2000),
        "brought over": thing("c", "import"),
        "a paper's": thing("d", "document"),
        "a paper's, corrected": thing("e", "document", changed=3000),
        "a paper's, done": thing("f", "document", changed=4000, state="done"),
        "a paper's, dropped": thing("g", "document", changed=5000, state="cancelled"),
        "a paper's, repeated": thing("h", "document", rule=monthly),
        "a paper's, a reminder set later": thing("i", "document"),
        "a paper's, a reminder taken off": thing("j", "document"),
        "of a paper with no time": thing("k", "document"),
        "a paper's, made a bill": thing("l", "document", rule=monthly),
    }
    conn.execute("UPDATE item SET nudge = 1 WHERE text = 'l'")
    for name in ("a paper's", "a paper's, corrected", "a paper's, repeated"):
        filed(things[name], "jan")
    filed(things["a paper's, repeated"], "feb", "period")
    filed(things["of a paper with no time"], "odd")
    reminder(things["a paper's"], 1000.2)  # its own, set in the same call
    reminder(things["a paper's, a reminder set later"], 9000)
    for name in ("a paper's, a reminder taken off", "a paper's, made a bill"):
        reminder(things[name], 1000.2, "cancelled")
    before = [tuple(row) for row in conn.execute("SELECT * FROM item ORDER BY id")]
    conn.execute("DELETE FROM schema_version WHERE version = 61")

    assert db.migrate(conn) == 75
    after = conn.execute("SELECT * FROM item ORDER BY id").fetchall()
    assert [tuple(row)[: len(before[0])] for row in after] == before
    found = {name: (after[item - 1]["person_at"], after[item - 1]["paper_at"]) for name, item in things.items()}
    january, february = 1798884000, 1801562400
    taken_off = found.pop("a paper's, a reminder taken off")  # when, nothing says: as if just now
    assert taken_off[0] > 1_700_000_000
    assert found == {
        "a person's": (1000, None),
        "a person's, changed": (2000, None),
        "brought over": (1000, None),
        "a paper's": (None, january),
        "a paper's, corrected": (3000, january),
        "a paper's, done": (4000, None),
        "a paper's, dropped": (5000, None),
        "a paper's, repeated": (None, february),
        "a paper's, a reminder set later": (9000, None),
        "of a paper with no time": (None, None),
        "a paper's, made a bill": (None, None),  # whose own reminder the filing took off
    }
    named = {name for name, item in things.items() if after[item - 1]["named_at"] is not None}
    assert named == {
        "a person's", "a person's, changed", "brought over", "a paper's, corrected", "a paper's, done",
        "a paper's, dropped",
    }  # fmt: skip
    assert after[things["a paper's, corrected"] - 1]["named_at"] == 3000
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
