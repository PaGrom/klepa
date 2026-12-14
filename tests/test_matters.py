"""Matters and items: every reminder hangs on an item; done is the item occurrence's (design 2026-12-14-klepa-matters)."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from klepa_core import matters
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.recurrence import Rule
from klepa_core.reminders import Reminders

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


def test_occurrence_adds_the_lead_time():
    moment = datetime(2026, 2, 3, 9, 0, tzinfo=ZoneInfo("Europe/Belgrade"))
    assert matters.occurrence_of(moment, 28) == "2026-03-03"
    assert matters.occurrence_of(moment, 0) == "2026-02-03"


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

    assert db.migrate(conn) == 31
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
