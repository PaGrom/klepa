"""The matter tools (matters PR 2/4): matters finds and shows things, matter makes and keeps them."""

import json
from datetime import date, time

import pytest

from helpers import MEMBER, OWNER
from klepa_core.host.matter_tools import ALONE
from klepa_core.host.tools import ToolRefused
from klepa_core.recurrence import Rule
from test_memory_tools import call, mem, turn  # noqa: F401  (mem is a fixture)
from test_plan_tools import after_a_letter, at, box  # noqa: F401  (box is a fixture)
from test_tools import store


def owner(box):  # noqa: F811
    turn(box, OWNER, "run-1", "things", 10)


def member(box):  # noqa: F811
    turn(box, MEMBER, "run-2", "things", 20)


def test_matter_makes_one_and_a_second_with_the_same_title_is_already_there(box):  # noqa: F811
    owner(box)
    assert call(box, "matter", {"title": "Trip to Belgrade"})["id"] == "m1"
    again = call(box, "matter", {"title": "trip to  BELGRADE!"})
    assert (again["status"], again["id"]) == ("already there", "m1")


def test_a_private_matter_is_the_persons_and_the_other_member_cannot_see_it(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "My doctor", "private": True})
    assert box[0].conn.execute("SELECT space_id FROM matter").fetchone()[0] == "personal:owner"
    member(box)
    assert call(box, "matters", {}, run_id="run-2")["matters"] == []
    with pytest.raises(ToolRefused, match="no such matter"):
        call(box, "matter", {"id": "m1", "title": "Mine now"}, run_id="run-2")


def test_a_shared_matter_links_only_shared_records_and_a_personal_one_also_the_owners(box):  # noqa: F811
    conn = box[0].conn
    store(conn, "ev-mine", "owner", "blood.pdf", private=True)
    store(conn, "ev-ours", "owner", "bill.pdf")
    owner(box)
    call(box, "matter", {"title": "House"})
    with pytest.raises(ToolRefused, match="a family thing takes only family records"):
        call(box, "matter", {"id": "m1", "title": "House", "records": ["ev-mine"]})
    call(box, "matter", {"id": "m1", "title": "House", "records": ["ev-ours"]})
    call(box, "matter", {"title": "Health", "private": True, "records": ["ev-mine", "ev-ours"]})
    linked = conn.execute("SELECT matter_id, evidence_id FROM matter_record ORDER BY 1, 2").fetchall()
    assert [tuple(row) for row in linked] == [(1, "ev-ours"), (2, "ev-mine"), (2, "ev-ours")]


def test_matters_finds_by_title_notes_record_label_and_item_text_most_recent_first(box):  # noqa: F811
    conn = box[0].conn
    store(conn, "ev-t", "owner", "tickets.pdf")
    conn.execute("UPDATE evidence SET label = 'Belgrade tickets' WHERE id = 'ev-t'")
    owner(box)
    call(box, "matter", {"title": "Car insurance"})
    call(box, "matter", {"title": "Spring trip", "records": ["ev-t"]})
    call(box, "matter", {"title": "House", "notes": "the plumber from belgrade street"})
    call(box, "matter", {"title": "Vet"})
    conn.execute("UPDATE matter SET updated_at = id")
    found = call(box, "matters", {"query": "Belgrade"})["matters"]
    assert [item["id"] for item in found] == ["m3", "m2"]


def test_matters_without_query_lists_open_matters_and_loose_items_with_their_reminders(box):  # noqa: F811
    tools = box[0]
    owner(box)
    call(box, "matter", {"title": "House"})
    tools.reminders.create(
        creator="owner", recipients=["owner"], text="call the landlord", rule=Rule("once"), start=date(2027, 1, 20),
        at=time(9), exact=True, night_ok=False, private=False, run_id=None,
    )  # fmt: skip
    listed = call(box, "matters", {})
    assert [item["title"] for item in listed["matters"]] == ["House"]
    loose = listed["loose"]
    assert [(item["id"], item["text"], item["date"]) for item in loose] == [("i1", "call the landlord", "2027-01-20")]
    reminder = loose[0]["reminders"][0]
    assert (reminder["days_before"], reminder["time"], reminder["for"]) == (0, "09:00", ["Owner"])
    assert reminder["next"]["date"] == "2027-01-20"
    assert loose[0]["waits_done"] is None


def test_matters_by_id_returns_the_matter_in_full(box):  # noqa: F811
    conn = box[0].conn
    store(conn, "ev-p", "owner", "policy.pdf")
    owner(box)
    call(box, "matter", {"title": "Car insurance", "notes": "Allianz, renews in March", "records": ["ev-p"]})
    whole = call(box, "matters", {"id": "m1"})["matter"]
    assert (whole["id"], whole["title"], whole["notes"]) == ("m1", "Car insurance", "Allianz, renews in March")
    assert whole["records"] == [{"id": "ev-p", "label": "policy.pdf"}]
    assert whole["items"] == []


def test_a_matter_titled_with_its_record_id_shows_the_records_name(box):  # noqa: F811
    """#260: a matter the v31 migration named by an id, its record having neither label nor name then."""
    conn = box[0].conn
    store(conn, "ev-1", "owner", "policy.pdf")
    conn.execute("UPDATE evidence SET label = 'Car insurance' WHERE id = 'ev-1'")
    conn.execute(
        "INSERT INTO matter(space_id, title, state, created_by, created_at, updated_at) "
        "VALUES ('shared', 'ev-1', 'open', 'owner', 1, 1)"
    )
    conn.execute("INSERT INTO matter_record(matter_id, evidence_id, added_by, added_at) VALUES (1, 'ev-1', 'klepa', 1)")
    owner(box)
    assert call(box, "matters", {})["matters"][0]["title"] == "Car insurance"


def test_close_and_reopen_a_matter(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Trip"})
    assert call(box, "matter", {"id": "m1", "title": "Trip", "close": True})["status"] == "closed"
    assert call(box, "matters", {})["matters"] == []
    assert call(box, "matter", {"id": "m1", "title": "Trip", "close": False})["status"] == "open"
    assert [item["id"] for item in call(box, "matters", {})["matters"]] == ["m1"]


def test_an_item_id_given_for_a_matter_is_refused_with_what_to_use(box):  # noqa: F811
    owner(box)
    with pytest.raises(ToolRefused, match="i3 is an item; a matter's id starts with m"):
        call(box, "matter", {"id": "i3", "title": "x"})


def test_the_list_shows_how_each_reminder_comes_again(box):  # noqa: F811
    """Ported from the retired reminders tool (#200): the cadence is part of what the model sees."""
    owner(box)
    call(box, "plan", {"text": "pay the bill", "date": "2027-01-20", "remind": [{}]})
    call(box, "plan", {"text": "dog pill", "date": "2027-01-21",
                       "remind": [{"comes_again": {"every": "day", "until_done": True}}]})  # fmt: skip
    call(box, "plan", {"text": "call grandma", "date": "2027-01-22", "todo": False, "remind": [{}]})
    loose = call(box, "matters", {})["loose"]
    assert {item["text"]: item["reminders"][0]["comes_again"] for item in loose} == {
        "pay the bill": {"every": "hour", "times": 3},
        "dog pill": {"every": "day", "until_done": True},
        "call grandma": None,
    }


def _loose_repeat(tools, rule, start, text="a repeat"):
    return tools.reminders.create(
        creator="owner", recipients=["owner"], text=text, rule=rule, start=start, at=time(9), exact=True,
        night_ok=True, private=False, run_id=None,
    )  # fmt: skip


def test_a_repeat_anchored_in_the_past_shows_no_stale_date_but_its_rule_in_words_and_next_day(box):  # noqa: F811
    tools = box[0]
    owner(box)
    _loose_repeat(tools, Rule.parse({"kind": "yearly", "day": 3, "month": 9}), date(2026, 12, 19), "a birthday")
    item = call(box, "matters", {})["loose"][0]
    assert "date" not in item
    assert "since" not in item
    assert item["repeat"]["kind"] == "yearly"  # the bare rule, as plan takes it back
    assert item["repeats"] == "yearly on 3 September"
    assert item["next"] == "2027-09-03"
    assert item["reminders"][0]["next"]["date"] == "2027-09-03"


def test_a_repeat_anchored_in_the_future_says_since_when_and_its_next_day_is_that_one(box):  # noqa: F811
    tools = box[0]
    owner(box)
    _loose_repeat(tools, Rule.parse({"kind": "days", "every": 60}), date(2027, 2, 15))
    item = call(box, "matters", {})["loose"][0]
    assert (item["since"], item["next"], item["repeats"]) == ("2027-02-15", "2027-02-15", "every 60 days")
    assert "date" not in item


def test_a_repeat_with_an_end_keeps_its_start_beside_it(box):  # noqa: F811
    tools = box[0]
    owner(box)
    _loose_repeat(tools, Rule("daily"), date(2027, 1, 1))
    tools.conn.execute("UPDATE item SET end_date = '2027-01-31'")
    item = call(box, "matters", {})["loose"][0]
    assert (item["since"], item["until"]) == ("2027-01-01", "2027-01-31")


def test_matters_says_how_many_items_and_loose_ones_it_left_out(box, monkeypatch):  # noqa: F811
    from klepa_core import matters as kept
    from klepa_core.host import matter_tools

    conn = box[0].conn
    owner(box)
    call(box, "matter", {"title": "House"})
    for number in range(4):
        item = kept.new_item(conn, space_id="shared", created_by="owner", text=f"to do {number}",
                             on_date=None, rule=None, todo=True, now=1.0)  # fmt: skip
        if number < 3:
            kept.update_item(conn, item, 1.0, matter_id=1)
    monkeypatch.setattr(matter_tools, "ITEMS_PER_MATTER", 2)
    monkeypatch.setattr(matter_tools, "LOOSE_SHOWN", 0)
    listed = call(box, "matters", {})
    assert (len(listed["matters"][0]["items"]), listed["matters"][0]["more"]) == (2, 1)
    assert (listed["loose"], listed["more_loose"]) == ([], 1)
    whole = call(box, "matters", {"id": "m1"})["matter"]
    assert len(whole["items"]) == 3
    assert "more" not in whole


def test_matters_and_week_say_where_klepas_reminders_are():
    from klepa_core.host.instruction import MATTERS
    from klepa_core.host.matter_tools import MATTERS_TOOL
    from klepa_core.host.tools import TOOLS

    assert "asked what is set, call it without query and list every one" in MATTERS_TOOL.description
    assert "a reminder a record or note mentions is history" in MATTERS_TOOL.description
    week = next(tool for tool in TOOLS if tool.name == "week")
    assert "from today to Sunday" in week.description
    assert MATTERS in week.description


def test_matters_says_how_many_things_it_left_out_and_a_query_gives_no_count(box, monkeypatch):  # noqa: F811
    from klepa_core.host import matter_tools

    owner(box)
    for title in ("House", "Car", "Vet"):
        call(box, "matter", {"title": title})
    monkeypatch.setattr(matter_tools, "MATTERS_SHOWN", 1)
    listed = call(box, "matters", {})
    assert (len(listed["matters"]), listed["more_matters"]) == (1, 2)
    assert "more_matters" not in call(box, "matters", {"query": "House"})


@pytest.mark.parametrize(
    ("spec", "start", "repeats", "following"),
    [
        ({"kind": "monthly", "day": 11}, date(2026, 12, 19), "monthly on day 11", "2027-02-11"),
        ({"kind": "days", "every": 3}, date(2026, 12, 22), "every 3 days", "2027-01-15"),
        ({"kind": "daily"}, date(2026, 12, 19), "daily", "2027-01-15"),
    ],
)
def test_a_moved_repeat_anchored_in_the_past_carries_its_words_and_next_day(box, spec, start, repeats, following):  # noqa: F811
    tools = box[0]
    owner(box)
    _loose_repeat(tools, Rule.parse(spec), start)
    item = call(box, "matters", {})["loose"][0]
    assert "date" not in item
    assert (item["repeats"], item["next"]) == (repeats, following)


# ---- #680: "show what you added", after the catch-up's message ----
def catchup_told(box, effects, ago=0):  # noqa: F811
    """A catch-up's notice over (item, kind) pairs, as Notices keeps it, some days ago."""
    conn, at = box[0].conn, box[0].clock() - ago * 86400
    record = f"old{conn.execute('SELECT COUNT(*) FROM evidence').fetchone()[0]}"
    store(conn, record, "owner", f"{record}.pdf")
    filing = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) "
        "VALUES (?, 'h', 'shared', 'done', 1)",
        (record,),
    ).lastrowid
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, 0, 'done', 1)",
        (filing, record),
    )
    made = [
        conn.execute(
            "INSERT INTO filing_effect(filing_id, kind, item_id, created_at) VALUES (?, ?, ?, ?)",
            (filing, kind, item, at),
        ).lastrowid
        for item, kind in effects
    ]
    conn.execute(
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at) "
        "VALUES ('owner', 'catchup', ?, ?, 'sent', ?)",
        (json.dumps(made), f"catchup:{made[0]}-{made[-1]}", at),
    )


def kept_item(box, text, *, by="owner", space="shared"):  # noqa: F811
    from klepa_core import matters as kept

    return kept.new_item(
        box[0].conn, space_id=space, created_by=by, text=text, on_date=None, rule=None, todo=True, now=1
    )


def test_matters_shows_what_the_catchup_added(box):  # noqa: F811
    from klepa_core import matters as kept

    owner(box)
    member(box)
    kept_item(box, "said by a person")
    gas, tax, gone = (kept_item(box, text) for text in ("gas", "tax", "gone"))
    theirs = kept_item(box, "the member's own", by="member", space="personal:member")
    catchup_told(box, [(tax, "added")], ago=40)
    catchup_told(box, [(tax, "period")], ago=1)
    catchup_told(box, [(gas, "added"), (gas, "closed"), (gone, "added"), (theirs, "added")])
    kept.set_state(box[0].conn, gas, "done", 1)
    kept.set_state(box[0].conn, gone, "cancelled", 1)
    answer = call(box, "matters", {"added": True})
    assert set(answer) == {"from_documents"}  # that list alone
    latest, before = answer["from_documents"]
    assert [(item["text"], item["did"]) for item in latest["items"]] == [("gas", ["added", "marked paid"])]
    assert [(item["text"], item["did"]) for item in before["items"]] == [("tax", ["given a period"])]
    assert str(latest["told"]) != str(before["told"])
    mine = call(box, "matters", {"added": True}, run_id="run-2")["from_documents"]
    assert [item["text"] for item in mine[0]["items"]] == ["the member's own"]


def test_matters_says_a_payment_was_undone_since(box):  # noqa: F811
    from klepa_core import matters as kept

    owner(box)
    tax, fine = kept_item(box, "tax"), kept_item(box, "fine")
    kept.set_state(box[0].conn, fine, "done", 1)
    catchup_told(box, [(tax, "closed"), (fine, "closed")])
    box[0].conn.execute(
        "INSERT INTO filing_notice(person_id, mode, effects, outbound_key, state, created_at) "
        "VALUES ('owner', 'fresh', '[1]', 'filed:owner:1-1', 'sent', ?)",
        (box[0].clock(),),
    )
    [told] = call(box, "matters", {"added": True})["from_documents"]  # a fresh notice is no catch-up
    assert [item["did"] for item in told["items"]] == [["marked paid, undone since"], ["marked paid"]]


def test_matters_with_nothing_added_lately_says_so(box):  # noqa: F811
    owner(box)
    answer = call(box, "matters", {"added": True})
    assert answer["from_documents"] == []
    assert "30 days" in answer["say"]


def test_matters_caps_what_the_catchup_added(box, monkeypatch):  # noqa: F811
    from klepa_core.host import matter_tools

    owner(box)
    monkeypatch.setattr(matter_tools, "LOOSE_SHOWN", 2)
    catchup_told(box, [(kept_item(box, f"thing {n}"), "added") for n in range(5)])
    [told] = call(box, "matters", {"added": True})["from_documents"]
    assert (len(told["items"]), told["more"]) == (2, 3)


@pytest.mark.parametrize("order", [("matter_tools", "tools"), ("tools", "matter_tools")])
def test_the_tool_modules_load_in_either_order(order):
    """#286: the module of things imported first failed, so a test file of it could not run alone."""
    import subprocess
    import sys

    lines = [f"import klepa_core.host.{name}" for name in order]
    lines += ["from klepa_core.host.tools import TOOLS, specs", "print(*(tool.name for tool in TOOLS))",
              "print(*(spec['name'] for spec in specs()))"]  # fmt: skip
    done = subprocess.run([sys.executable, "-c", "\n".join(lines)], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    listed, given = (line.split() for line in done.stdout.splitlines())
    assert listed == given
    assert {"plan", "drop", "remember"} <= set(listed)
    assert len(listed) == len(set(listed))


# ---- who sees a thing (#736) ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(("given", "sees"), [
    ({}, "the whole family"),
    ({"private": False}, "the whole family"),
    ({"private": True}, ALONE),
])  # fmt: skip
def test_a_new_thing_says_who_sees_it(box, given, sees):  # noqa: F811
    owner(box)
    made = call(box, "matter", {"title": "Gift ideas"} | given)
    assert (made["status"], made["seen_by"]) == ("made", sees)
    assert "who sees it" in made["say"]
    again = call(box, "matter", {"title": "gift ideas"} | given)
    assert (again["status"], again["seen_by"]) == ("already there", sees)
    assert call(box, "matters", {})["matters"][0]["seen_by"] == sees
    assert call(box, "matters", {"id": "m1"})["matter"]["seen_by"] == sees


def test_a_family_thing_is_not_made_private_in_silence(box):  # noqa: F811
    """Its other readers would go on seeing the surprise written into it."""
    owner(box)
    call(box, "matter", {"title": "Birthday"})
    with pytest.raises(ToolRefused, match="the whole family sees that thing"):
        call(box, "matter", {"id": "m1", "notes": "a surprise: a kite", "private": True})
    assert box[0].conn.execute("SELECT notes FROM matter").fetchone()[0] == ""


def test_a_personal_thing_is_not_said_to_be_shared(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Gift ideas", "private": True})
    answer = call(box, "matter", {"id": "m1", "notes": "a kite", "private": False})  # a model may fill in every field
    assert (answer["status"], answer["seen_by"]) == ("changed", ALONE)
    assert answer["say"].startswith("It stays private. Only if they asked now to share it")
    assert "say" not in call(box, "matter", {"id": "m1", "notes": "a kite", "private": True})


def test_a_private_item_does_not_go_into_a_family_thing(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Birthday"})
    with pytest.raises(ToolRefused, match="the whole family sees that thing"):
        call(box, "plan", {"text": "buy a kite", "matter": "m1", "private": True})
    call(box, "plan", {"text": "buy a kite", "private": True})
    with pytest.raises(ToolRefused, match="the whole family sees that thing"):
        call(box, "plan", {"id": "i1", "matter": "m1", "private": True})
    assert box[0].conn.execute("SELECT matter_id FROM item").fetchall()[0][0] is None
    call(box, "plan", {"text": "a cake", "matter": "m1"})
    with pytest.raises(ToolRefused, match="call again without private"):  # it is there already (the review)
        call(box, "plan", {"id": "i2", "text": "a surprise: a kite", "private": True})
    assert box[0].conn.execute("SELECT text FROM item WHERE id = 2").fetchone()[0] == "a cake"
    call(box, "matter", {"title": "Gift ideas", "private": True})
    assert call(box, "plan", {"id": "i2", "matter": "m2", "private": True})["seen_by"] == ALONE


def test_who_gets_the_reminders_of_a_private_item_is_named(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Gift ideas", "private": True})
    both = {"date": "2027-01-20", "remind": [{"for": "both"}]}
    told = "the person who writes to you, and Member too"
    assert call(box, "plan", {"text": "a kite", "matter": "m1"} | both)["seen_by"] == told
    assert call(box, "plan", {"text": "a drum", "private": True} | both)["seen_by"] == told
    alone = call(box, "plan", {"text": "a flute", "private": True, "date": "2027-01-20", "remind": [{}]})
    assert alone["seen_by"] == ALONE
    assert call(box, "plan", {"id": "i3", "remind": [{"for": "both"}], "private": True})["seen_by"] == told
    assert call(box, "plan", {"text": "a flute", "private": True} | both)["seen_by"] == told  # already there


@pytest.mark.parametrize("remind", [[{}], []])
def test_one_taken_off_a_private_item_sees_its_new_words_no_more(box, remind):  # noqa: F811
    """#740, and never "only you" while another member reads it."""
    owner(box)
    call(box, "plan", {"text": "a cake", "private": True, "date": "2027-01-20", "remind": [{"for": "both"}]})
    changed = call(box, "plan", {"id": "i1", "text": "a surprise", "private": True, "remind": remind})
    member(box)
    seen = [item["text"] for item in call(box, "matters", {}, run_id="run-2")["loose"]]
    assert (seen, changed["seen_by"]) == ([], ALONE)


def test_one_whose_reminder_came_and_comes_again_is_named(box):  # noqa: F811
    """Until ✅ it goes on coming to them, in the item's new words."""
    owner(box)
    call(box, "matter", {"title": "Gift ideas", "private": True})
    call(box, "plan", {"text": "a cake", "matter": "m1", "date": "2027-01-16", "remind": [{"for": "both"}]})
    at(box, 2027, 1, 16, 9, 1)
    box[0].reminders.fire_due()
    assert box[0].conn.execute("SELECT state FROM reminder").fetchone()[0] == "done"
    changed = call(box, "plan", {"id": "i1", "text": "a surprise"})
    assert changed["seen_by"] == "the person who writes to you, and Member too"
    off = call(box, "plan", {"id": "i1", "remind": []})
    assert off["seen_by"] == ALONE


def test_the_author_of_an_item_who_no_longer_sees_it_is_not_named(box):  # noqa: F811
    member(box)
    call(box, "matter", {"title": "Birthday"}, run_id="run-2")
    call(box, "plan", {"text": "a kite", "matter": "m1"}, run_id="run-2")
    owner(box)
    call(box, "matter", {"title": "Gift ideas", "private": True})
    assert call(box, "plan", {"id": "i1", "matter": "m2"})["seen_by"] == ALONE


def test_a_household_bill_is_not_made_private_in_silence(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "water", "date": "2027-01-20"})
    box[0].conn.execute("UPDATE item SET nudge = 1, source = 'document'")
    with pytest.raises(ToolRefused, match="the whole family sees that thing"):
        call(box, "plan", {"id": "i1", "text": "a surprise", "private": True})


def test_who_would_get_a_reminder_that_waits_for_its_button_is_named(box):  # noqa: F811
    after_a_letter(box)
    planned = call(box, "plan", {"text": "a kite", "private": True, "date": "2027-01-20", "remind": [{"for": "both"}]})
    assert planned["reminders"][0]["status"] == "waits_for_the_persons_button"
    assert planned["seen_by"] == "the person who writes to you, and Member too"


@pytest.mark.parametrize("private", [{}, {"private": False}])
def test_an_item_moved_to_a_family_thing_is_said_to_be_seen_by_all(box, private):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Gift ideas", "private": True})
    call(box, "matter", {"title": "Birthday"})
    call(box, "plan", {"text": "a kite", "matter": "m1"})
    moved = call(box, "plan", {"id": "i1", "matter": "m2"} | private)
    assert moved["seen_by"] == "the whole family"
    assert "The whole family sees it now" in moved["say"]
    later = call(box, "plan", {"id": "i1", "text": "a big kite"} | private)
    assert later["seen_by"] == "the whole family"
    assert "sees it now" not in later["say"]
    call(box, "matter", {"title": "Party"})
    again = call(box, "plan", {"id": "i1", "matter": "m3"} | private)  # they saw it before too
    assert (again["seen_by"], "sees it now" in again["say"]) == ("the whole family", False)


def test_a_family_twin_of_a_private_list_is_not_made_unasked(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Gift ideas", "private": True})
    again = call(box, "matter", {"title": "gift ideas"})
    assert (again["status"], again["id"], again["seen_by"]) == ("already there", "m1", ALONE)
    assert "private: false" in again["say"]
    asked = call(box, "matter", {"title": "gift ideas", "private": False})
    assert (asked["status"], asked["seen_by"], asked["private_one"]) == ("made", "the whole family", "m1")
    member(box)
    other = call(box, "matter", {"title": "Gift ideas"}, run_id="run-2")  # another's private one is not told of
    assert (other["status"], other["id"]) == ("already there", "m2")


def test_an_item_of_a_thing_says_who_sees_it(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Birthday"})
    call(box, "matter", {"title": "Gift ideas", "private": True})
    assert call(box, "plan", {"text": "a cake", "matter": "m1"})["seen_by"] == "the whole family"
    assert call(box, "plan", {"text": "a kite", "matter": "m2"})["seen_by"] == ALONE
    assert call(box, "plan", {"text": "buy milk"})["seen_by"] == ALONE  # #1169: a loose one's too


def test_matters_finds_another_form_of_a_word_the_exact_one_first(box):  # noqa: F811
    """Else a second list is made beside the first."""
    owner(box)
    call(box, "matter", {"title": "Presents for Natasha"})
    call(box, "matter", {"title": "Present"})
    call(box, "matter", {"title": "Vet"})
    box[0].conn.execute("UPDATE matter SET updated_at = id")
    assert [m["id"] for m in call(box, "matters", {"query": "Natashas present"})["matters"]] == ["m1", "m2"]
    assert [m["id"] for m in call(box, "matters", {"query": "presents"})["matters"]] == ["m1", "m2"]
    assert [m["id"] for m in call(box, "matters", {"query": "present"})["matters"]] == ["m2", "m1"]
    assert call(box, "matters", {"query": "tv"})["matters"] == []


def test_matters_finds_a_thing_of_no_matter_by_its_word(box):  # noqa: F811
    """#789: the visit stood in no matter, the word found another one alone, and the model asked for everything."""
    owner(box)
    call(box, "matter", {"title": "Dentist bills"})
    call(box, "plan", {"text": "Milk", "date": "2027-01-16"})
    call(box, "plan", {"text": "Visit the dentists", "date": "2027-01-17"})
    call(box, "plan", {"text": "Call the dentist", "date": "2027-01-18"})
    call(box, "plan", {"text": "Pay the dentist", "matter": "m1", "date": "2027-01-18"})
    found = call(box, "matters", {"query": "dentist"})
    assert [m["id"] for m in found["matters"]] == ["m1"]
    assert [item["text"] for item in found["loose"]] == ["Visit the dentists", "Call the dentist"]
    assert call(box, "matters", {"query": "dentists"})["loose"][0]["text"] == "Visit the dentists"
    assert call(box, "matters", {"query": "tv"})["loose"] == []  # and so nothing is left to look for
    call(box, "plan", {"text": "Come home, phone mother", "date": "2027-01-19"})  # "me", "the": inside its words
    more = call(box, "matters", {"query": "remind me about the dentist"})["loose"]
    assert [item["text"] for item in more] == ["Visit the dentists", "Call the dentist"]
    assert len(call(box, "matters", {})["loose"]) == 4


def test_matters_finds_by_a_word_only_what_the_person_sees(box):  # noqa: F811
    owner(box)
    call(box, "plan", {"text": "A kite for the member", "private": True, "date": "2027-01-16"})
    call(box, "plan", {"text": "Fly the kite", "date": "2027-01-16", "remind": [{"time": "12:00", "for": "both"}]})
    assert len(call(box, "matters", {"query": "kite"})["loose"]) == 2
    turn(box, MEMBER, "run-2", "the kite", 20)
    seen = call(box, "matters", {"query": "kite"}, run_id="run-2")["loose"]
    assert [item["text"] for item in seen] == ["Fly the kite"]


def test_matters_does_not_take_one_year_for_another(box):  # noqa: F811
    owner(box)
    call(box, "matter", {"title": "Tax 2027"})
    assert call(box, "matters", {"query": "2026"})["matters"] == []
