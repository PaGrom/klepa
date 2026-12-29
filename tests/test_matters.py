"""Matters and items: every reminder hangs on an item; done is the item occurrence's (design of 2026-12-14)."""

import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters
from klepa_core.db import transaction
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.matter_tools import _waits
from klepa_core.recurrence import Rule
from klepa_core.reminders import ReminderRefused, Reminders

ZONE = ZoneInfo("Europe/Berlin")


@pytest.fixture
def conn(core_db):
    return core_db[1]


@pytest.fixture
def reminders(core_db):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    clock = lambda: datetime(2027, 1, 15, 9, tzinfo=ZONE).timestamp()  # noqa: E731
    outbox = Outbox(conn, None, EventLog(conn), clock=clock)
    return Reminders(conn, outbox, cfg.locale, members, ZONE, (time(23), time(8)), True, EventLog(conn), clock=clock)


def fact(conn, key, value, *, version=1, evidence="ev-1", space="shared"):
    columns = {
        "key": key,
        "version": version,
        "space_id": space,
        "statement": f"it ends on {value}",
        "field_kind": "date:expiry",
        "field_value": value,
        "source_kind": "record",
        "source_evidence_id": evidence,
        "source_page": 1,
        "quote": f"until {value}",
        "status": "extracted",
        "derived_under_external": 1,
        "created_by": "owner",
        "created_at": 1.0,
    }
    conn.execute(
        f"INSERT INTO fact({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})", tuple(columns.values())
    )


def item(conn, rule=None, on=date(2027, 2, 3)):
    return matters.new_item(
        conn,
        space_id="shared",
        created_by="owner",
        text="pay the bill",
        on_date=on,
        rule=rule or Rule("once"),
        todo=True,
        now=1.0,
    )


def row(conn, table, id_):
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (id_,)).fetchone()


def test_close_marks_a_one_off_done_and_reopen_opens_it(conn):
    thing = item(conn)
    matters.close(conn, thing, "2027-02-03", "owner", 1.0)
    assert row(conn, "item", thing)["state"] == "done"
    assert matters.done_row(conn, thing, "2027-02-03")["done_by"] == "owner"
    matters.reopen(conn, thing, "2027-02-03")
    assert row(conn, "item", thing)["state"] == "open"
    assert matters.done_row(conn, thing, "2027-02-03") is None


def test_close_of_a_repeat_keeps_it_open(conn):
    thing = item(conn, Rule("monthly", day=3))
    matters.close(conn, thing, "2027-02-03", "owner", 1.0)
    assert row(conn, "item", thing)["state"] == "open"
    assert conn.execute("SELECT count(*) FROM item_done WHERE item_id = ?", (thing,)).fetchone()[0] == 1


def test_bind_fact_puts_the_item_on_the_deadline(conn, reminders):
    created = reminders.create(
        creator="owner", recipients=["owner"], text="renew the insurance", rule=Rule("once"), start=date(2027, 2, 3),
        at=time(10), exact=True, night_ok=False, private=False, run_id=None,
    )  # fmt: skip
    thing = item(conn)
    conn.execute("UPDATE reminder SET item_id = ? WHERE id = ?", (thing, created.id))
    fact(conn, "insurance-end", "2027-03-03")
    fact(conn, "vague", "soon")
    matters.bind_fact(conn, created.id, "vague", 1)
    assert row(conn, "item", thing)["on_date"] == "2027-02-03"
    assert row(conn, "reminder", created.id)["days_before"] == 0
    matters.bind_fact(conn, created.id, "insurance-end", 1)
    assert row(conn, "item", thing)["on_date"] == "2027-03-03"
    assert row(conn, "item", thing)["fact_key"] == "insurance-end"
    assert row(conn, "reminder", created.id)["days_before"] == 28


# ---- schema 31: reminders migrated to items -------------------------------------------------------------------------
@pytest.fixture
def old(tmp_path, make_config):
    """A db at schema 30 with its members, filled the way the test install was."""
    from helpers import at_schema_30
    from klepa_core import db

    conn = at_schema_30(tmp_path / "old.db")
    db.seed(conn, make_config())
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, label) "
        "VALUES ('ev-1', 'shared', 'file', 'policy.pdf', 'a', 'a', 'x', 1, 'x', 't', 'telegram', 1, 1, 1, 'owner', "
        "'k1', 'stored', 'Car insurance'), ('ev-2', 'shared', 'file', 'bill.pdf', 'b', 'b', 'x', 1, 'y', 't', "
        "'telegram', 1, 2, 2, 'owner', 'k2', 'stored', NULL)"
    )
    return conn


def old_reminder(conn, *, text="pay the bill", rule=None, start="2027-02-03", state="active", until_done=1,
                 fact=None, cancelled=False):  # fmt: skip
    cursor = conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done, fact_key, fact_version) "
        "VALUES ('shared', 'owner', '[\"owner\"]', ?, ?, ?, '09:00', 1, 0, ?, 1, 1, NULL, ?, ?, ?)",
        (
            text,
            (rule or Rule("once")).to_json(),
            start,
            "cancelled" if cancelled else state,
            until_done,
            None if fact is None else fact,
            None if fact is None else 1,
        ),
    )
    return int(cursor.lastrowid or 0)


def old_firing(conn, reminder, occurrence="2027-02-03T09:00:00+01:00", *, done_by=None, done_at=None, again=None):
    conn.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats, "
        "next_repeat_at, done_by, done_at) VALUES (?, 1, ?, 1, 'sent', 1, 0, ?, ?, ?)",
        (reminder, occurrence, again, done_by, done_at),
    )


def migrated(conn):
    from klepa_core import db

    assert db.migrate(conn) == 70
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def item_of(conn, reminder):
    return conn.execute(
        "SELECT i.*, r.days_before FROM item i JOIN reminder r ON r.item_id = i.id WHERE r.id = ?", (reminder,)
    ).fetchone()


def test_migration_makes_an_item_per_reminder(old):
    ids = [old_reminder(old, text=f"thing {n}", rule=Rule("monthly", day=3) if n else None) for n in range(3)]
    migrated(old)
    assert old.execute("SELECT count(*) FROM item").fetchone()[0] == 3
    assert old.execute("SELECT count(*) FROM reminder WHERE item_id IS NULL").fetchone()[0] == 0
    for n, reminder in enumerate(ids):
        thing = item_of(old, reminder)
        source = old.execute("SELECT rule FROM reminder WHERE id = ?", (reminder,)).fetchone()[0]
        assert (thing["text"], thing["space_id"], thing["created_by"]) == (f"thing {n}", "shared", "owner")
        assert (thing["rule"], thing["on_date"], thing["todo"]) == (source, "2027-02-03", 1)
        assert (thing["source"], thing["state"], thing["matter_id"]) == ("person", "open", None)


def test_migration_keeps_a_waiting_one_off_open(old):
    reminder = old_reminder(old, state="done")
    old_firing(old, reminder, again=99.0)
    migrated(old)
    assert item_of(old, reminder)["state"] == "open"
    assert old.execute("SELECT next_repeat_at FROM reminder_firing").fetchone()[0] == 99.0


def test_migration_closes_what_was_marked(old):
    reminder = old_reminder(old, state="done")
    old_firing(old, reminder, done_by="klepa:owner", done_at=5.0)
    migrated(old)
    thing = item_of(old, reminder)
    assert thing["state"] == "done"
    done = old.execute("SELECT * FROM item_done WHERE item_id = ?", (thing["id"],)).fetchone()
    assert (done["occurrence"], done["done_by"], done["done_at"]) == ("2027-02-03", "klepa:owner", 5.0)


def test_migration_closes_a_repeat_occurrence_but_keeps_the_repeat_open(old):
    reminder = old_reminder(old, rule=Rule("monthly", day=3))
    old_firing(old, reminder, done_by="owner", done_at=5.0)
    migrated(old)
    thing = item_of(old, reminder)
    assert thing["state"] == "open"
    assert old.execute("SELECT occurrence FROM item_done").fetchone()[0] == "2027-02-03"


def test_migration_closes_a_one_off_that_never_waited(old):
    reminder = old_reminder(old, state="done", until_done=0)
    old_firing(old, reminder)
    migrated(old)
    assert item_of(old, reminder)["state"] == "done"
    assert item_of(old, reminder)["todo"] == 0


def test_migration_keeps_cancelled(old):
    reminder = old_reminder(old, cancelled=True)
    migrated(old)
    assert item_of(old, reminder)["state"] == "cancelled"


def test_migration_puts_a_bound_reminder_on_its_deadline(old):
    fact(old, "insurance-end", "2027-03-03", evidence="ev-1")
    fact(old, "bill-due", "2027-03-01", evidence="ev-2")
    reminder = old_reminder(old, text="renew the insurance", fact="insurance-end")
    again = old_reminder(old, text="check the insurance", fact="insurance-end")
    bill = old_reminder(old, text="pay the bill", fact="bill-due")
    migrated(old)
    thing = item_of(old, reminder)
    assert (thing["on_date"], thing["days_before"]) == ("2027-03-03", 28)
    assert (thing["fact_key"], thing["fact_version"]) == ("insurance-end", 1)
    matter = old.execute("SELECT * FROM matter WHERE id = ?", (thing["matter_id"],)).fetchone()
    assert (matter["title"], matter["space_id"], matter["state"]) == ("Car insurance", "shared", "open")
    link = old.execute("SELECT * FROM matter_record WHERE matter_id = ?", (matter["id"],)).fetchone()
    assert (link["evidence_id"], link["added_by"]) == ("ev-1", "klepa")
    assert item_of(old, again)["matter_id"] == matter["id"]  # one matter per record
    other = old.execute("SELECT title FROM matter WHERE id = ?", (item_of(old, bill)["matter_id"],)).fetchone()
    assert other[0] == "bill.pdf"  # no label: the file's name


def test_migration_leaves_a_deadline_before_the_reminder_where_it_was(old):
    fact(old, "gone", "2027-01-01")
    reminder = old_reminder(old, fact="gone")
    migrated(old)
    assert (item_of(old, reminder)["on_date"], item_of(old, reminder)["days_before"]) == ("2027-02-03", 0)


def test_migration_marks_an_accepted_offer_as_from_a_document(old):
    fact(old, "insurance-end", "2027-03-03")
    old.execute(
        "INSERT INTO deadline_digest(id, space_id, state, candidates, queued_at) VALUES (1, 'shared', 'done', '[]', 1)"
    )
    old.execute(
        "INSERT INTO deadline_offer(digest_id, space_id, fact_key, fact_version, line, text, remind_date, "
        "remind_time, deadline, state, created_at) VALUES (1, 'shared', 'insurance-end', 1, 'l', 't', "
        "'2027-02-03', '09:00', '2027-03-03', 'accepted', 1)"
    )
    reminder = old_reminder(old, fact="insurance-end")
    plain = old_reminder(old)
    migrated(old)
    assert item_of(old, reminder)["source"] == "document"
    assert item_of(old, plain)["source"] == "person"


def test_migration_fills_item_occurrence(old):
    fact(old, "insurance-end", "2027-03-03")
    bound = old_reminder(old, fact="insurance-end")
    plain = old_reminder(old)
    old_firing(old, bound)
    old_firing(old, plain, "2027-02-04T22:30:00+01:00")
    migrated(old)
    rows = old.execute("SELECT reminder_id, item_occurrence FROM reminder_firing ORDER BY reminder_id").fetchall()
    assert [tuple(row) for row in rows] == [(bound, "2027-03-03"), (plain, "2027-02-04")]


# ---- reminders on items: done is the item occurrence's --------------------------------------------------------------
from helpers import MEMBER, OWNER  # noqa: E402
from test_reminders import at, make, setup  # noqa: E402, F401  (setup is a fixture)
from test_until_done import button, delivered, edits, messages  # noqa: E402


def test_create_makes_a_loose_item(setup):  # noqa: F811
    reminders, conn, _, _ = setup
    created = make(reminders, start=date(2027, 1, 16))
    thing = item_of(conn, created.id)
    assert (thing["matter_id"], thing["text"], thing["space_id"]) == (None, "pay the bill", "shared")
    assert (thing["on_date"], thing["todo"], thing["source"], thing["days_before"]) == ("2027-01-16", 1, "person", 0)
    once = make(reminders, "water the flowers", until_done=False)
    assert item_of(conn, once.id)["todo"] == 0


def test_a_firing_records_its_item_occurrence(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    created = make(reminders)
    conn.execute("UPDATE reminder SET days_before = 2 WHERE id = ?", (created.id,))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    assert conn.execute("SELECT item_occurrence FROM reminder_firing").fetchone()[0] == "2027-01-17"


def test_a_button_from_before_the_upgrade_closes_the_migrated_item(old, make_config):
    cfg = make_config()
    reminder = old.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done) VALUES ('shared', 'owner', '[\"owner\", \"member\"]', "
        "'pay the bill', ?, '2027-01-15', '10:00', 1, 0, 'done', 1, 1, NULL, 1)",
        (Rule("once").to_json(),),
    ).lastrowid
    firing = old.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats, "
        "next_repeat_at) VALUES (?, 1, '2027-01-15T10:00:00+01:00', 1, 'sent', 1, 0, 99)",
        (reminder,),
    ).lastrowid
    outbox = Outbox(old, None, EventLog(old))
    for person, chat, message in (("owner", OWNER, 500), ("member", MEMBER, 600)):
        key = f"reminder:{firing}:{person}"
        labels = (("✅ Done", "reminder_done:"), ("⏰ In an hour", "reminder_later:"))
        keyboard = [[{"text": label, "callback_data": f"{action}{firing}:{person}"} for label, action in labels]]
        outbox.enqueue_text(key, chat, "Reminder: pay the bill", reply_markup={"inline_keyboard": keyboard})
        delivered(old, key, message)
        for action in ("reminder_done:", "reminder_later:"):
            old.execute(
                "INSERT INTO button_action(id, action, chat_id, outbound_key, expires_at) VALUES (?, ?, ?, ?, ?)",
                (f"{action}{firing}:{person}", f"{action}{firing}", chat, key, 9e9),
            )
    migrated(old)
    members = {member.person_id: member for member in cfg.members}
    clock = lambda: datetime(2027, 1, 15, 10, 30, tzinfo=ZONE).timestamp()  # noqa: E731
    reminders = Reminders(
        old, Outbox(old, None, EventLog(old), clock=clock), cfg.locale, members, ZONE, (time(23), time(8)), True,
        EventLog(old), clock=clock,
    )  # fmt: skip
    assert reminders.marked(button(old, f"reminder:{firing}:member", "reminder_done:"), "member") is True
    thing = item_of(old, reminder)
    assert matters.done_row(old, thing["id"], "2027-01-15")["done_by"] == "member"
    assert thing["state"] == "done"
    assert any(chat == OWNER and "✓ Member" in json.dumps(markup, ensure_ascii=False) for chat, markup in edits(old))


def test_done_today_leaves_tomorrow_open(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    created = make(reminders, rule=Rule("daily"))
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_done:"), "owner") is True
    assert _waits(conn, item_of(conn, created.id)["id"]) is None
    at(clock, 2027, 1, 16, 10, 0, 1)
    reminders.fire_due()
    key, _, _, buttons = messages(conn)[-1]
    assert key == "reminder:2:owner"
    assert buttons == ["✅ Done", "⏰ In an hour"]
    assert _waits(conn, item_of(conn, created.id)["id"]) is not None
    assert reminders.marked(button(conn, "reminder:2:owner", "reminder_done:"), "owner") is True


def test_undo_reopens_a_one_off_item(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    created = make(reminders)
    pressed = make(reminders, "call the bank")
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    item = item_of(conn, created.id)["id"]
    reminders.done_item("owner", item, None, undo=False)
    assert item_of(conn, created.id)["state"] == "done"
    reminders.done_item("owner", item, None, undo=True)
    assert item_of(conn, created.id)["state"] == "open"
    again = conn.execute("SELECT next_repeat_at FROM reminder_firing WHERE reminder_id = ?", (created.id,))
    assert again.fetchone()[0] == clock() + 3600
    delivered(conn, "reminder:2:owner", 501)
    assert reminders.marked(button(conn, "reminder:2:owner", "reminder_done:"), "owner") is True
    with pytest.raises(ReminderRefused, match="a person marked it done; Klepa does not open that"):
        reminders.done_item("owner", item_of(conn, pressed.id)["id"], None, undo=True)


def test_cancel_and_restore_carry_the_item(setup):  # noqa: F811
    reminders, conn, _, _ = setup
    created = make(reminders, start=date(2027, 1, 16))
    reminders.cancel("owner", created.id)
    assert item_of(conn, created.id)["state"] == "cancelled"
    reminders.restore("owner", created.id)
    assert item_of(conn, created.id)["state"] == "open"


def test_move_carries_the_item_date(setup):  # noqa: F811
    reminders, conn, _, _ = setup
    created = make(reminders)
    reminders.move("owner", created.id, date(2027, 1, 20), None)
    assert item_of(conn, created.id)["on_date"] == "2027-01-20"


def test_v31_drops_the_old_columns(conn):
    reminder = {row[1] for row in conn.execute("PRAGMA table_info(reminder)")}
    firing = {row[1] for row in conn.execute("PRAGMA table_info(reminder_firing)")}
    assert not {"fact_key", "fact_version"} & reminder
    assert not {"done_by", "done_at"} & firing
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# ---- the final review's fixes ---------------------------------------------------------------------------------------
def test_a_same_day_move_after_done_comes_with_live_buttons(setup):  # noqa: F811
    """I1: pressed ✅ at 10:00, then "remind me again at 18:00": the 18:00 time is a new thing to do."""
    reminders, conn, clock, _ = setup
    created = make(reminders)
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_done:"), "owner") is True
    reminders.move("owner", created.id, date(2027, 1, 15), time(18))
    at(clock, 2027, 1, 15, 18, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:2:owner", 501)
    assert _waits(conn, item_of(conn, created.id)["id"]) is not None
    assert reminders.marked(button(conn, "reminder:2:owner", "reminder_done:"), "owner") is True


def test_a_private_reminder_from_a_shared_record_keeps_its_matter_private(old):
    """I2: a personal reminder bound to a shared record's deadline: its matter is the person's, never the family's;
    a shared reminder bound to a personal record gets no matter at all."""
    fact(old, "insurance-end", "2027-03-03", evidence="ev-1")
    mine = old_reminder(old, fact="insurance-end")
    old.execute("UPDATE reminder SET space_id = 'personal:owner' WHERE id = ?", (mine,))
    shared = old_reminder(old, fact="insurance-end")
    old.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'ev-2'")
    fact(old, "private-due", "2027-03-01", evidence="ev-2", space="personal:owner")
    leak = old_reminder(old, fact="private-due")
    migrated(old)
    spaces = {
        reminder: old.execute(
            "SELECT m.space_id FROM item i JOIN matter m ON m.id = i.matter_id WHERE i.id = ?",
            (item_of(old, reminder)["id"],),
        ).fetchone()
        for reminder in (mine, shared, leak)
    }
    assert spaces[mine][0] == "personal:owner"
    assert spaces[shared][0] == "shared"
    assert spaces[leak] is None
    assert item_of(old, mine)["matter_id"] != item_of(old, shared)["matter_id"]


def test_a_one_off_that_never_waits_is_done_when_it_came(setup):  # noqa: F811
    """I3: not until done, it fired its last time: nothing of it is left to do."""
    reminders, conn, clock, _ = setup
    created = make(reminders, until_done=False)
    waits = make(reminders, "call the bank")
    at(clock, 2027, 1, 15, 10, 0, 1)
    reminders.fire_due()
    assert item_of(conn, created.id)["state"] == "done"
    assert item_of(conn, waits.id)["state"] == "open"


def test_a_one_off_passed_over_by_a_restore_is_done(setup):  # noqa: F811
    from klepa_core.reminders import skip_through

    reminders, conn, clock, _ = setup
    created = make(reminders, until_done=False)
    at(clock, 2027, 1, 15, 10, 0, 1)
    skip_through(conn, ZONE, clock(), EventLog(conn))
    assert item_of(conn, created.id)["state"] == "done"


def test_keep_after_an_earlier_deadline_puts_the_item_on_the_reminder_day(conn, reminders):
    """Rebound to a date before the reminder: the item is on the reminder's day, no lead time (§5.9 call 6)."""
    created = reminders.create(
        creator="owner", recipients=["owner"], text="renew the insurance", rule=Rule("once"), start=date(2027, 2, 3),
        at=time(10), exact=True, night_ok=False, private=False, run_id=None,
    )  # fmt: skip
    fact(conn, "insurance-end", "2027-03-03")
    fact(conn, "insurance-end", "2027-01-20", version=2)
    matters.bind_fact(conn, created.id, "insurance-end", 1)
    matters.bind_fact(conn, created.id, "insurance-end", 2)
    thing = item_of(conn, created.id)
    assert (thing["on_date"], thing["days_before"], thing["fact_version"]) == ("2027-02-03", 0, 2)


def test_migration_keeps_a_moved_one_off_open(old):
    """A one-off pressed done and then moved: still to come, so still open."""
    reminder = old_reminder(old)
    old.execute("UPDATE reminder SET next_due = 9e9 WHERE id = ?", (reminder,))
    old_firing(old, reminder, "2027-01-30T09:00:00+01:00", done_by="owner", done_at=5.0)
    migrated(old)
    assert item_of(old, reminder)["state"] == "open"


def test_a_repeat_bound_to_a_deadline_keeps_its_own_days(old, conn, reminders):
    """A daily reminder about a deadline: its occurrences are its days, not the deadline moved by a lead time."""
    fact(old, "insurance-end", "2027-03-03")
    daily = old_reminder(old, rule=Rule("daily"), fact="insurance-end")
    old_firing(old, daily)
    migrated(old)
    assert (item_of(old, daily)["on_date"], item_of(old, daily)["days_before"]) == ("2027-02-03", 0)
    assert old.execute("SELECT item_occurrence FROM reminder_firing").fetchone()[0] == "2027-02-03"
    created = reminders.create(
        creator="owner", recipients=["owner"], text="check the insurance", rule=Rule("daily"), start=date(2027, 2, 3),
        at=time(10), exact=True, night_ok=False, private=False, run_id=None,
    )  # fmt: skip
    fact(conn, "insurance-end", "2027-03-03")
    matters.bind_fact(conn, created.id, "insurance-end", 1)
    thing = item_of(conn, created.id)
    assert (thing["fact_key"], thing["on_date"], thing["days_before"]) == ("insurance-end", "2027-02-03", 0)


def test_migration_survives_an_occurrence_without_a_local_date(old):
    """A firing whose occurrence is not an ISO time must not stop Core from starting: its due moment says the day."""
    reminder = old_reminder(old)
    old.execute(
        "INSERT INTO reminder_firing(reminder_id, version, occurrence, due_at, state, created_at, repeats) "
        "VALUES (?, 1, 'garbled', ?, 'sent', 1, 0)",
        (reminder, datetime(2027, 2, 3, 9, tzinfo=ZONE).timestamp()),
    )
    migrated(old)
    assert old.execute("SELECT item_occurrence FROM reminder_firing").fetchone()[0] == "2027-02-03"


# ---- reminders on an item (matters PR 2/4, task 2) -------------------------------------------------------------------
def on_item(reminders, conn, *, day=date(2027, 1, 20), leads=(2, 1), rule=None, todo=True, every="hour"):
    """An item and its reminders, each `lead` days before it at 10:00."""
    item = matters.new_item(
        conn, space_id="shared", created_by="owner", text="pay the bill", on_date=day, rule=rule or Rule("once"),
        todo=todo, now=1.0,
    )  # fmt: skip
    made = [
        reminders.create(
            creator="owner",
            recipients=["owner"],
            text="pay the bill",
            rule=rule or Rule("once"),
            start=day - timedelta(days=lead),
            at=time(10),
            exact=True,
            night_ok=False,
            private=False,
            run_id=None,
            until_done=todo,
            again_every=every,
            item=item,
            days_before=lead,
        )
        for lead in leads
    ]
    return item, made


def test_a_reminder_on_an_item_makes_no_item_of_its_own(setup):  # noqa: F811
    reminders, conn, _, _ = setup
    item, _ = on_item(reminders, conn)
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1
    rows = conn.execute("SELECT item_id, days_before, start_date FROM reminder ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [(item, 2, "2027-01-18"), (item, 1, "2027-01-19")]


def test_two_reminders_on_one_item_share_its_done(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    item, _ = on_item(reminders, conn)
    at(clock, 2027, 1, 18, 10, 0, 1)
    assert reminders.fire_due() == 1
    delivered(conn, "reminder:1:owner", 500)
    assert reminders.marked(button(conn, "reminder:1:owner", "reminder_done:"), "owner")
    at(clock, 2027, 1, 19, 10, 0, 1)
    assert reminders.fire_due() == 0
    assert conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()[0] == "done"
    assert conn.execute("SELECT COUNT(*) FROM reminder_firing").fetchone()[0] == 1


def test_a_later_reminder_of_the_same_occurrence_ends_the_earlier_ones_repeats(setup):  # noqa: F811
    """§5.9 call 5: within one occurrence, the later reminder takes over from the earlier one's comes-again."""
    reminders, conn, clock, _ = setup
    on_item(reminders, conn, every="day")
    at(clock, 2027, 1, 18, 10, 0, 1)
    reminders.fire_due()
    delivered(conn, "reminder:1:owner", 500)
    assert conn.execute("SELECT next_repeat_at FROM reminder_firing WHERE id = 1").fetchone()[0] is not None
    at(clock, 2027, 1, 19, 9, 0, 1)  # before the daily repeat at 10:00
    reminders.fire_due()
    at(clock, 2027, 1, 19, 10, 0, 1)
    assert reminders.fire_due() == 1
    assert conn.execute("SELECT next_repeat_at FROM reminder_firing WHERE id = 1").fetchone()[0] is None
    spent = conn.execute("SELECT used_at FROM button_action WHERE outbound_key = 'reminder:1:owner'").fetchall()
    assert spent
    assert all(row[0] is not None for row in spent)


def test_a_done_occurrence_never_fires(setup):  # noqa: F811
    """Paid early: done before its reminder, the reminder passes it over."""
    reminders, conn, clock, _ = setup
    item, made = on_item(reminders, conn, leads=(1,))
    at(clock, 2027, 1, 17, 12, 0)
    with transaction(conn):
        reminders.close_occurrence(item, "2027-01-20", "owner", clock(), by_klepa=True)
    at(clock, 2027, 1, 19, 10, 0, 1)
    assert reminders.fire_due() == 0
    row = conn.execute("SELECT state, next_due FROM reminder WHERE id = ?", (made[0].id,)).fetchone()
    assert (row["state"], row["next_due"]) == ("done", None)


def test_a_cancelled_or_done_one_off_item_fires_nothing(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    item, _ = on_item(reminders, conn, leads=(1,))
    matters.set_state(conn, item, "cancelled", 1.0)
    at(clock, 2027, 1, 19, 10, 0, 1)
    assert reminders.fire_due() == 0
    assert conn.execute("SELECT COUNT(*) FROM outbound WHERE idempotency_key LIKE 'reminder:%'").fetchone()[0] == 0


def test_the_press_for_another_creates_on_the_waiting_item(setup):  # noqa: F811
    reminders, conn, clock, _ = setup
    at(clock, 2027, 1, 15, 9, 0)
    item = matters.new_item(
        conn, space_id="shared", created_by="owner", text="pay the bill", on_date=date(2027, 1, 20),
        rule=Rule("once"), todo=True, now=1.0,
    )  # fmt: skip
    first = datetime(2027, 1, 19, 10, tzinfo=ZONE)
    payload = {"recipients": ["owner", "member"], "text": "pay the bill", "rule": Rule("once").to_json(),
               "start": "2027-01-19", "at": "10:00", "exact": True, "night_ok": False, "private": False,
               "run_id": None, "first": first.isoformat(), "first_at": None, "until_done": True, "fact": None,
               "again_every": "hour", "again_times": 3, "item": item, "days_before": 1}  # fmt: skip
    reminders.ask("owner", OWNER, None, payload)
    reminders.say_unsaid(older_than=0)
    pressed = conn.execute("SELECT * FROM button_action WHERE action LIKE 'remind:%'").fetchone()
    assert reminders.pressed(pressed, "owner")
    row = conn.execute("SELECT item_id, days_before FROM reminder").fetchone()
    assert tuple(row) == (item, 1)
    assert conn.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1


def test_cancel_without_the_item_leaves_it_open(setup):  # noqa: F811
    reminders, conn, _, _ = setup
    item, made = on_item(reminders, conn)
    reminders.cancel("owner", made[0].id, item_too=False)
    assert conn.execute("SELECT state FROM item WHERE id = ?", (item,)).fetchone()[0] == "open"
    assert conn.execute("SELECT state FROM reminder WHERE id = ?", (made[0].id,)).fetchone()[0] == "cancelled"


@pytest.fixture
def v45_seeded(tmp_path, make_config):
    """A db at schema 45, before bills and summaries, with one item of each shape a family has."""
    from helpers import at_schema_45
    from klepa_core import db

    conn = at_schema_45(tmp_path / "v45.db")
    db.seed(conn, make_config())
    daily, monthly = Rule("daily").to_json(), Rule("monthly", day=28).to_json()
    once = Rule("once").to_json()
    items = [  # text, on_date, rule, todo, state, fact_key, source
        ("visit", "2027-01-20", once, 0, "open", None, "person"),
        ("renew permit", "2027-03-01", once, 1, "open", "fact:permit", "document"),
        ("take pills", "2026-12-21", daily, 1, "open", None, "person"),
        ("pay rent", "2026-12-28", monthly, 1, "open", None, "person"),
        ("old bill", "2026-11-01", once, 1, "done", None, "person"),
        ("idea", None, None, 1, "cancelled", None, "person"),
        ("odd", None, monthly, 1, "open", None, "import"),
        ("accepted deadline", "2027-02-01", once, 1, "open", "fact:accepted", "document"),
    ]
    for text, on, rule, todo, state, key, source in items:
        conn.execute(
            "INSERT INTO item(space_id, created_by, text, on_date, rule, todo, state, fact_key, fact_version, source, "
            "created_at, updated_at) VALUES ('shared', 'owner', ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)",
            (text, on, rule, todo, state, key, None if key is None else 1, source),
        )
    pills = conn.execute("SELECT id FROM item WHERE text = 'take pills'").fetchone()[0]
    conn.execute(
        "INSERT INTO reminder(space_id, created_by, recipients, text, rule, start_date, at_time, exact, night_ok, "
        "state, created_at, fired_until, next_due, until_done, item_id) VALUES ('shared', 'owner', '[\"owner\"]', "
        "'take pills', ?, '2026-12-21', '07:00', 1, 0, 'active', 1, 1, 2, 1, ?)",
        (daily, pills),
    )
    digest = conn.execute(
        "INSERT INTO deadline_digest(space_id, state, candidates, queued_at) VALUES ('shared', 'done', '[]', 1)"
    ).lastrowid
    for key, state in (("fact:declined", "declined"), ("fact:accepted", "accepted")):
        conn.execute(
            "INSERT INTO deadline_offer(digest_id, space_id, fact_key, fact_version, line, text, remind_date, "
            "remind_time, deadline, state, answered_by, created_at) VALUES (?, 'shared', ?, 1, 'a line', ?, "
            "'2027-02-09', '09:00', '2027-02-10', ?, 'owner', 5)",
            (digest, key, f"pay {key}", state),
        )
    return conn


def test_v46_backfills_kind_by_structure(v45_seeded):
    from klepa_core import db

    conn = v45_seeded
    db.migrate(conn)
    kinds = dict(conn.execute("SELECT text, kind FROM item WHERE fact_key IS NOT 'fact:declined'").fetchall())
    assert kinds["visit"] == "event"
    assert kinds["renew permit"] == "due"
    assert kinds["take pills"] == "task"
    assert kinds["pay rent"] == "due"
    assert kinds["odd"] == "due"


def test_v46_leaves_reminders_and_states_untouched(v45_seeded):
    from klepa_core import db

    conn = v45_seeded
    before = [tuple(row) for row in conn.execute("SELECT * FROM reminder ORDER BY id")]
    states = [tuple(row) for row in conn.execute("SELECT id, state FROM item ORDER BY id")]
    assert db.migrate(conn) == 70
    after = [tuple(row) for row in conn.execute("SELECT * FROM reminder ORDER BY id")]
    assert after == [(*row, None) for row in before]  # and no time of its words yet (#1153)
    last = states[-1][0]
    assert [tuple(row) for row in conn.execute("SELECT id, state FROM item WHERE id <= ? ORDER BY id", (last,))] == (
        states
    )
    assert conn.execute("SELECT COUNT(*) FROM due_period").fetchone()[0] == 0  # rows come from ensure_rows
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v46_carries_a_declined_offer_as_a_cancelled_item(v45_seeded):
    from klepa_core import db
    from klepa_core.migrations.v46 import carry_declined_offers

    conn = v45_seeded
    db._v46(conn)  # schema 47 drops the offers right after
    assert carry_declined_offers(conn) == 0  # twice is once
    db.migrate(conn)
    row = conn.execute("SELECT state, kind, source, on_date FROM item WHERE fact_key = 'fact:declined'").fetchone()
    assert tuple(row) == ("cancelled", "due", "document", "2027-02-10")
    assert conn.execute("SELECT COUNT(*) FROM item WHERE fact_key = 'fact:accepted'").fetchone()[0] == 1


def test_bill_person_is_the_owner_the_member_or_the_creator(conn):
    """PR 2b: the person a nudged bill reminds: the owner for the household's, its space's person for a personal one,
    its creator for a person's own shared one."""

    def bill(space, creator, source):
        item = matters.new_item(conn, space_id=space, created_by=creator, text="pay", on_date=date(2027, 1, 20),
                                rule=Rule("monthly", day=20), todo=True, kind="due", now=0.0,
                                source=source)  # fmt: skip
        matters.update_item(conn, item, 0.0, nudge=1)
        return conn.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()

    assert matters.bill_person(bill("shared", "member", "document"), "owner") == "owner"
    assert matters.bill_person(bill("personal:member", "owner", "document"), "owner") == "member"
    assert matters.bill_person(bill("shared", "member", "person"), "owner") == "member"
