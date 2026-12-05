"""Stage 4b part 2: deadlines from documents. Core picks the archive's deadlines, a background turn of the space's
reader offers a reminder for each in Klepa's words, Core sends them with its own buttons, and a press sets the reminder
bound to its fact (design 2026-12-05-klepa-stage4b-deadlines-design.md)."""

import json
from datetime import time
from zoneinfo import ZoneInfo

import pytest

from helpers import reader_of
from klepa_core.deadlines import Deadlines, OfferRefused
from klepa_core.events import EventLog
from klepa_core.host.tools import ToolRefused
from klepa_core.reminders import Reminders
from test_reader import box  # noqa: F401  (a fixture)
from test_tools import NOW, signed

ZONE = ZoneInfo("Europe/Berlin")  # NOW is 2027-01-15 09:00 there
QUIET = (time(23), time(8))


@pytest.fixture
def dl(core_db):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from klepa_core.gatekeeper.outbox import Outbox

    events = EventLog(conn)
    outbox = Outbox(conn, None, events, bot="family")
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, QUIET, True, events, clock=lambda: NOW)
    return Deadlines(conn, outbox, cfg.locale, members, ZONE, QUIET, reminders, events, clock=lambda: NOW)


def fact(conn, key, value, *, space="shared", kind="date:expiry", version=1, status="extracted", **extra):
    """A fact as memory keeps it, from a record."""
    columns = {
        "key": key,
        "version": version,
        "space_id": space,
        "statement": f"something ends on {value}",
        "field_kind": kind,
        "field_value": value,
        "source_kind": "record",
        "source_evidence_id": "ev-1",
        "source_page": 1,
        "quote": f"until {value}",
        "status": status,
        "derived_under_external": 1,
        "created_by": "owner",
        "created_at": NOW,
    } | extra
    return conn.execute(
        f"INSERT INTO fact({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", tuple(columns.values())
    ).lastrowid


def digest(conn, space="shared", candidates=(), state="running"):
    return conn.execute(
        "INSERT INTO deadline_digest(space_id, state, candidates, queued_at) VALUES (?, ?, ?, ?)",
        (space, state, json.dumps(list(candidates)), NOW),
    ).lastrowid


# ---- candidates ------------------------------------------------------------------------------------------------------
def test_candidates_are_current_dates_in_the_next_half_year(dl):
    conn = dl.conn
    fact(conn, "past", "2027-01-14")
    fact(conn, "today", "2027-01-15")
    fact(conn, "soon", "2027-01-25")
    fact(conn, "far", "2027-08-10")
    newer = fact(conn, "moved", "2027-02-01", version=2)
    fact(conn, "moved", "2027-01-20", superseded_by=newer)
    fact(conn, "hidden", "2027-01-26", status="hidden")
    confirmed = fact(conn, "said", "2027-03-01", status="confirmed")
    fact(conn, "clash", "2027-03-05", conflict_with=confirmed)
    fact(conn, "amount", "120", kind="amount")
    fact(conn, "fuzzy", "May 2027")
    assert dl.candidates("shared") == ["soon", "moved", "said"]


def test_candidates_leave_out_facts_with_a_bound_reminder_or_an_offer(dl):
    conn = dl.conn
    fact(conn, "bound", "2027-02-01")
    fact(conn, "offered", "2027-02-02")
    fact(conn, "merged", "2027-02-03")
    fact(conn, "free", "2027-02-04")
    conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, fact_key, fact_version) VALUES ('shared', 'owner', '[\"owner\"]', "
        "'x', '{\"kind\": \"once\"}', '2027-01-30', '09:00', 0, 0, 'active', 1, 1, 1, 'bound', 1)"
    )
    other = digest(conn, "personal:owner")
    conn.execute(
        "INSERT INTO deadline_offer(digest_id, space_id, fact_key, fact_version, also, line, text, remind_date, "
        "remind_time, deadline, state, created_at) VALUES (?, 'shared', 'offered', 1, '[\"merged\"]', 'l', 't', "
        "'2027-01-30', '09:00', '2027-02-02', 'declined', 1)",
        (other,),
    )
    assert dl.candidates("shared") == ["free"]


def test_candidates_are_the_spaces_own(dl):
    fact(dl.conn, "mine", "2027-02-01", space="personal:owner")
    fact(dl.conn, "ours", "2027-02-02")
    assert dl.candidates("shared") == ["ours"]
    assert dl.candidates("personal:owner") == ["mine"]


# ---- offers ----------------------------------------------------------------------------------------------------------
def offer(dl, digest_id, key="soon", **change):
    params = {"line": "The permit ends on 25.01.", "text": "renew the permit", "date": "2027-01-24", "time": None,
              "also": []} | change  # fmt: skip
    return dl.offer(digest_id, f"fact:{key}", **params)


def test_an_offer_is_stored_for_a_candidate(dl):
    fact(dl.conn, "soon", "2027-01-25", version=1)
    found = digest(dl.conn, candidates=["soon"])
    offer_id = offer(dl, found)
    row = dl.conn.execute("SELECT * FROM deadline_offer WHERE id = ?", (offer_id,)).fetchone()
    assert (row["fact_key"], row["fact_version"], row["deadline"]) == ("soon", 1, "2027-01-25")
    assert (row["remind_date"], row["remind_time"], row["state"]) == ("2027-01-24", "09:00", "offered")
    assert (row["line"], row["text"], row["space_id"]) == ("The permit ends on 25.01.", "renew the permit", "shared")


@pytest.mark.parametrize(
    ("key", "change", "why"),
    [
        ("other", {}, "not one of the listed"),
        ("soon", {"also": ["other"]}, "not one of the listed"),
        ("soon", {"also": ["soon"]}, "not one of the listed"),
        ("soon", {"line": "  "}, "one line"),
        ("soon", {"line": "x" * 201}, "one line"),
        ("soon", {"line": "two\nlines"}, "one line"),
        ("soon", {"text": ""}, "text"),
        ("soon", {"date": "2027-01-15"}, "after today"),
        ("soon", {"date": "2027-01-26"}, "after today"),
        ("soon", {"date": "24.01.2027"}, "after today"),
        ("soon", {"time": "23:30"}, "quiet hours"),
        ("soon", {"time": "9 am"}, "HH:MM"),
    ],
)
def test_an_offer_is_refused_outside_the_rules(dl, key, change, why):
    fact(dl.conn, "soon", "2027-01-25")
    fact(dl.conn, "other", "2027-01-27")
    found = digest(dl.conn, candidates=["soon"])
    with pytest.raises(OfferRefused, match=why):
        offer(dl, found, key, **change)
    assert dl.conn.execute("SELECT COUNT(*) FROM deadline_offer").fetchone()[0] == 0


def test_a_deadline_is_offered_once_in_a_digest(dl):
    for key in ("a", "b"):
        fact(dl.conn, key, "2027-01-25")
    found = digest(dl.conn, candidates=["a", "b"])
    offer(dl, found, "a", also=["b"])
    for key in ("a", "b"):
        with pytest.raises(OfferRefused, match="offered already"):
            offer(dl, found, key)


def test_at_most_twenty_offers_in_a_digest(dl):
    keys = [f"k{n}" for n in range(21)]
    for key in keys:
        fact(dl.conn, key, "2027-01-25")
    found = digest(dl.conn, candidates=keys)
    for key in keys[:20]:
        offer(dl, found, key)
    with pytest.raises(OfferRefused, match="at most 20"):
        offer(dl, found, keys[20])


def test_a_digest_that_is_over_offers_nothing(dl):
    fact(dl.conn, "soon", "2027-01-25")
    found = digest(dl.conn, candidates=["soon"], state="done")
    with pytest.raises(OfferRefused, match="over"):
        offer(dl, found)


# ---- the digest's turn may only offer ----------------------------------------------------------------------------
def digest_run(conn, space="shared", candidates=("soon",), run_id="dig-1"):
    peer = reader_of(space)
    found = digest(conn, space, candidates)
    message = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, (SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message), ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    conn.execute("UPDATE deadline_digest SET host_message_id = ? WHERE id = ?", (message, found))
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, peer, peer, NOW, message, NOW, NOW + 600),
    )
    return found


OFFER = {"fact": "fact:soon", "line": "The permit ends on 25.01.", "text": "renew", "date": "2027-01-24"}


def test_a_digest_turn_offers_through_the_tool(box, dl):  # noqa: F811
    box.deadlines = dl
    fact(box.conn, "soon", "2027-01-25")
    digest_run(box.conn)
    assert box.call("offer_deadline", signed("offer_deadline", OFFER, "dig-1", "o1")) == {"status": "offered"}
    with pytest.raises(ToolRefused, match="offered already"):
        box.call("offer_deadline", signed("offer_deadline", OFFER, "dig-1", "o2"))


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        ("get", {"id": "ev-1"}),
        ("search", {"query": "permit"}),
        ("remember", {"statement": "s", "quote": "q"}),
        ("remind", {"text": "x", "date": "2027-01-20"}),
        ("save_text", {"id": "ev-1", "page": 1, "part": 1, "text": "x"}),
    ],
)
def test_a_digest_turn_may_only_offer(box, dl, tool, params):  # noqa: F811
    box.deadlines = dl
    digest_run(box.conn)
    with pytest.raises(ToolRefused, match="a deadline digest may only offer"):
        box.call(tool, signed(tool, params, "dig-1", "c1"))


def test_no_persons_turn_offers_a_deadline(box, dl):  # noqa: F811
    from helpers import OWNER

    box.deadlines = dl
    fact(box.conn, "soon", "2027-01-25")
    digest(box.conn, candidates=["soon"])
    box.conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'text', ?, 5, ?, 1, ?)",
        (OWNER, OWNER, NOW),
    )
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES ('talk-1', 'boot', ?, ?, ?, last_insert_rowid(), ?, ?)",
        (OWNER, OWNER, NOW, NOW, NOW + 600),
    )
    with pytest.raises(ToolRefused, match="only a deadline digest offers"):
        box.call("offer_deadline", signed("offer_deadline", OFFER, "talk-1", "c1"))
