"""Bills PR 2a: a record's filing. A record whose extraction ended with a date in it is filed by a background turn on
its space's reader: at once and fresh when a person sent it in the last day, else silently, and the documents Klepa
already holds are filed silently by a daily catch-up (from the current month on)."""

import asyncio
from datetime import UTC, date, datetime

from helpers import OWNER, job_of, reader_of, record
from klepa_core import filing, matters
from test_reader import Alerts, Gate, Resets, photo, states, waiting_file, worker  # noqa: F401 (the worker fixture)

NOW = 1_800_000_000.0  # 2027-01-15 08:00 UTC
TODAY = date(2027, 1, 15)


def doc(conn, rid, *, message_id, channel="telegram", received=NOW - 3600, state="done"):
    """A record sent `received`, with an extraction in `state`; its extraction id."""
    record(conn, rid, chat_id=OWNER, message_id=message_id, name=f"{rid}.pdf", mime="application/pdf")
    conn.execute(
        "UPDATE evidence SET channel = ?, received_at = ? WHERE id = ?",
        (channel, datetime.fromtimestamp(received, UTC).isoformat(), rid),
    )
    cursor = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, 'h', 'shared', ?, 1)",
        (rid, state),
    )
    return cursor.lastrowid


def fact(conn, rid, value, *, repeat=None, kind="date:due", superseded=False, hidden=False, space="shared"):
    conn.execute(
        "INSERT INTO fact(key, version, space_id, statement, field_kind, field_value, source_kind, "
        "source_evidence_id, quote, status, superseded_by, derived_under_external, created_by, created_at, repeat) "
        "VALUES (?, 1, ?, 's', ?, ?, 'record', ?, 'q', ?, ?, 0, 'owner', 1, ?)",
        (f"fact:{rid}:{value}:{kind}", space, kind, value, rid, "hidden" if hidden else "extracted",
         99 if superseded else None, repeat),
    )  # fmt: skip


def filings(conn):
    return [
        (row["evidence_id"], row["fresh"], row["state"])
        for row in conn.execute("SELECT * FROM filing ORDER BY queued_at, extraction_id")
    ]


def test_a_fresh_record_with_a_date_is_queued_fresh(core_db):
    _, conn, _ = core_db
    extraction = doc(conn, "d1", message_id=1)
    fact(conn, "d1", "2027-02-10")
    assert filing.queue_for(conn, extraction, NOW) is True
    assert filings(conn) == [("d1", 1, "queued")]


def test_a_day_someone_kept_private_files_no_family_record(core_db):
    """#739: the family's filing would name it, and set a reminder of it for everyone."""
    _, conn, _ = core_db
    extraction = doc(conn, "d1", message_id=1)
    fact(conn, "d1", "2027-02-10", space="personal:owner")
    assert filing.queue_for(conn, extraction, NOW) is False
    assert filing.catch_up(conn, TODAY, NOW) == 0
    fact(conn, "d1", "2027-02-20")
    assert filing.queue_for(conn, extraction, NOW) is True
    text = filing.filing_text(conn, extraction, {"owner": "Owner", "member": "Member"}, TODAY, UTC)
    assert "2027-02-20" in text
    assert "2027-02-10" not in text


def test_a_fact_the_family_had_before_its_record_was_made_private_is_still_filed(core_db):
    _, conn, _ = core_db
    extraction = doc(conn, "d1", message_id=1)
    conn.execute("UPDATE evidence SET space_id = 'personal:owner' WHERE id = 'd1'")
    fact(conn, "d1", "2027-02-10")
    fact(conn, "d1", "2027-02-11", space="personal:owner")
    assert filing.queue_for(conn, extraction, NOW) is True
    text = filing.filing_text(conn, extraction, {"owner": "Owner", "member": "Member"}, TODAY, UTC)
    assert "2027-02-10" in text
    assert "2027-02-11" in text


def test_a_vault_or_old_record_is_queued_silent(core_db):
    _, conn, _ = core_db
    vault = doc(conn, "v1", message_id=1, channel="vault")
    old = doc(conn, "o1", message_id=2, received=NOW - 2 * 86400)
    for rid in ("v1", "o1"):
        fact(conn, rid, "2027-02-10")
    assert filing.queue_for(conn, vault, NOW)
    assert filing.queue_for(conn, old, NOW)
    assert sorted(filings(conn)) == [("o1", 0, "queued"), ("v1", 0, "queued")]


def test_a_record_without_date_facts_is_not_queued(core_db):
    _, conn, _ = core_db
    bare = doc(conn, "b1", message_id=1)
    gone = doc(conn, "g1", message_id=2)
    fact(conn, "g1", "2027-02-10", superseded=True)
    fact(conn, "g1", "2027-02-11", hidden=True)
    fact(conn, "g1", "4512", kind="number")
    assert filing.queue_for(conn, bare, NOW) is False
    assert filing.queue_for(conn, gone, NOW) is False
    assert filings(conn) == []


def test_an_extraction_is_filed_once(core_db):
    _, conn, _ = core_db
    extraction = doc(conn, "d1", message_id=1)
    fact(conn, "d1", "2027-02-10")
    assert filing.queue_for(conn, extraction, NOW) is True
    assert filing.queue_for(conn, extraction, NOW + 60) is False
    assert len(filings(conn)) == 1


def test_catchup_selects_by_window_link_and_filed(core_db):
    """The window is from 62 days before the month's first day to a year ahead; a record in a thing, one filed, or
    one whose extraction is not done is left; a failed filing is taken again."""
    _, conn, _ = core_db
    for number, (rid, value) in enumerate(
        [("in", "2027-02-10"), ("early", "2026-10-30"), ("late", "2028-01-16"), ("edge", "2026-10-31"),
         ("linked", "2027-02-11"), ("done", "2027-02-12"), ("failed", "2027-02-13")],
        start=1,
    ):  # fmt: skip
        doc(conn, rid, message_id=number, received=NOW - 30 * 86400)
        fact(conn, rid, value)
    doc(conn, "monthly", message_id=20, received=NOW - 30 * 86400)
    fact(conn, "monthly", "---10", repeat="monthly")
    doc(conn, "waiting", message_id=21, state="queued", received=NOW - 30 * 86400)
    fact(conn, "waiting", "2027-02-14")
    matter = matters.new_matter(conn, space_id="shared", title="Flat", notes="", created_by="owner", now=NOW)
    conn.execute("INSERT INTO matter_record VALUES (?, 'linked', 'owner', 1)", (matter,))
    for rid, state in (("done", "done"), ("failed", "failed")):
        conn.execute(
            "INSERT INTO filing(extraction_id, evidence_id, fresh, state, attempts, queued_at) "
            "SELECT id, evidence_id, 0, ?, 3, 1 FROM extraction WHERE evidence_id = ?",
            (state, rid),
        )
    assert filing.catch_up(conn, TODAY, NOW) == 4
    queued = {row[0] for row in filings(conn) if row[2] == "queued"}
    assert queued == {"in", "edge", "failed", "monthly"}
    assert conn.execute("SELECT attempts FROM filing WHERE evidence_id = 'failed'").fetchone()[0] == 0
    assert all(fresh == 0 for _, fresh, _ in filings(conn))
    assert filing.catch_up(conn, TODAY, NOW + 60) == 0  # queued already


def test_a_failed_filing_is_taken_again_only_a_week_later(core_db):
    """#602 M9: it was queued again every day, for good."""
    _, conn, _ = core_db
    extraction = doc(conn, "failed", message_id=1, received=NOW - 30 * 86400)
    fact(conn, "failed", "2027-02-13")
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, attempts, queued_at, ended_at) "
        "VALUES (?, 'failed', 0, 'failed', 3, 1, ?)",
        (extraction, NOW),
    )
    assert filing.catch_up(conn, TODAY, NOW + 86400) == 0
    assert filing.catch_up(conn, TODAY, NOW + 7 * 86400) == 1


def test_catchup_orders_due_dates_first(core_db):
    """R2.2's two passes: what is still ahead first, then the rest; the oldest record first within each."""
    _, conn, _ = core_db
    doc(conn, "past", message_id=1, received=NOW - 90 * 86400)
    fact(conn, "past", "2026-12-01")
    doc(conn, "ahead_new", message_id=2, received=NOW - 10 * 86400)
    fact(conn, "ahead_new", "2027-03-01")
    doc(conn, "ahead_old", message_id=3, received=NOW - 50 * 86400)
    fact(conn, "ahead_old", "2027-02-01")
    doc(conn, "today", message_id=4, received=NOW - 5 * 86400)
    fact(conn, "today", "2027-01-15")
    assert filing.catch_up(conn, TODAY, NOW) == 4
    assert [row[0] for row in filings(conn)] == ["ahead_old", "ahead_new", "today", "past"]


def test_an_extraction_ending_done_queues_its_filing(worker):  # noqa: F811
    from helpers import job_of

    reader, conn, clock, _, _, _, _ = worker
    record(conn, "d1", chat_id=OWNER, message_id=40, kind="file", name="a.pdf", mime="application/pdf")
    conn.execute(
        "UPDATE evidence SET received_at = ? WHERE id = 'd1'", (datetime.fromtimestamp(clock(), UTC).isoformat(),)
    )
    job_of(conn, "d1", "pdf", "done", "rent due 2027-02-10")
    fact(conn, "d1", "2027-02-10")
    asyncio.run(reader.step())
    message = conn.execute("SELECT host_message_id FROM extraction WHERE state = 'running'").fetchone()[0]
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert filings(conn) == [("d1", 1, "running")]  # fresh: filed in the same step, before anything else


def queued_filing(conn, rid, *, fresh, message_id, received):
    extraction = doc(conn, rid, message_id=message_id, received=received)
    fact(conn, rid, "2027-02-10")
    conn.execute(
        "INSERT INTO filing(extraction_id, evidence_id, fresh, state, queued_at) VALUES (?, ?, ?, 'queued', 1)",
        (extraction, rid, int(fresh)),
    )
    return extraction


def test_reader_issues_a_fresh_filing_before_readings(worker):  # noqa: F811
    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    queued_filing(conn, "d1", fresh=True, message_id=50, received=clock())
    asyncio.run(reader.step())
    assert filings(conn) == [("d1", 1, "running")]
    assert states(conn) == {"p1#1": "queued"}
    assert reader.current_kind(reader_of("shared")) == "filing"
    message = conn.execute("SELECT host_message_id FROM filing").fetchone()[0]
    assert conn.execute("SELECT chat_id FROM host_message WHERE id = ?", (message,)).fetchone()[0] == reader_of(
        "shared"
    )
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert filings(conn) == [("d1", 1, "done")]


def test_a_record_gone_since_it_was_queued_is_not_filed(worker):  # noqa: F811
    reader, conn, clock, _, _, _, _ = worker
    queued_filing(conn, "d1", fresh=True, message_id=50, received=clock())
    conn.execute("UPDATE evidence SET state = 'deleted' WHERE id = 'd1'")
    asyncio.run(reader.step())
    assert filings(conn) == [("d1", 1, "cancelled")]


def test_catchup_waits_for_quiet_hours_and_fresh_work(worker):  # noqa: F811
    reader, conn, clock, _, _, _, _ = worker
    queued_filing(conn, "s1", fresh=False, message_id=50, received=clock() - 30 * 86400)
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}
    assert filings(conn) == [("s1", 0, "queued")]
    conn.execute("UPDATE reading SET state = 'done'")
    reader.current = None
    reader.quiet = lambda: True
    asyncio.run(reader.step())
    assert filings(conn) == [("s1", 0, "queued")]
    reader.quiet = lambda: False
    asyncio.run(reader.step())
    assert filings(conn) == [("s1", 0, "running")]


def test_a_file_whose_program_is_missing_holds_up_no_silent_filing(worker):  # noqa: F811
    """#715, as for facts."""
    reader, conn, clock, _, _, _, queue = worker
    queued_filing(conn, "s1", fresh=False, message_id=50, received=clock() - 30 * 86400)
    record(conn, "v1", chat_id=OWNER, message_id=51, kind="voice")
    job_of(conn, "v1", "voice", "queued")
    asyncio.run(reader.step())
    assert filings(conn) == [("s1", 0, "queued")]
    queue.readable = lambda: frozenset({"pdf", "image"})
    asyncio.run(reader.step())
    assert filings(conn) == [("s1", 0, "running")]


def test_a_filing_failing_three_times_is_failed_and_logged(worker):  # noqa: F811
    reader, conn, clock, _, _, _, _ = worker
    queued_filing(conn, "d1", fresh=True, message_id=50, received=clock())
    for _ in range(3):
        asyncio.run(reader.step())
        message = conn.execute("SELECT host_message_id FROM filing WHERE state = 'running'").fetchone()[0]
        reader.on_reply(message, ok=False, kind="error")
        asyncio.run(reader.step())
    assert filings(conn) == [("d1", 1, "failed")]
    assert conn.execute("SELECT COUNT(*) FROM event_log WHERE kind = 'filing_failed'").fetchone()[0] == 1
    assert filing.catch_up(conn, TODAY, clock() + 7 * 86400) == 1  # a week later


def test_restore_requeues_running_filings(worker):  # noqa: F811
    """A filing a stopped Core (or a restore) left running is queued again at start, its message retired."""
    reader, conn, clock, _, _, _, _ = worker
    queued_filing(conn, "d1", fresh=True, message_id=50, received=clock())
    asyncio.run(reader.step())
    message = conn.execute("SELECT host_message_id FROM filing").fetchone()[0]
    reader.current = None
    reader.recover()
    assert filings(conn) == [("d1", 1, "queued")]
    assert conn.execute("SELECT host_message_id FROM filing").fetchone()[0] is None
    assert conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (message,)).fetchone()[0] is not None


def test_the_catchup_runs_at_ten_and_a_restore_knows_it(core_db):
    """A restore counts the catch-up done today only once its 10:00 has passed (#161)."""
    from zoneinfo import ZoneInfo

    from klepa_core.restore import _settle_daily_jobs

    cfg, conn, _ = core_db
    zone = ZoneInfo(cfg.timezone)
    assert datetime.fromtimestamp(NOW, zone).hour == 9
    _settle_daily_jobs(conn, cfg, zone, NOW)
    assert conn.execute("SELECT 1 FROM job_run WHERE name = 'catchup'").fetchone() is None
    _settle_daily_jobs(conn, cfg, zone, NOW + 3600 + 60)
    assert conn.execute("SELECT last_day FROM job_run WHERE name = 'catchup'").fetchone()[0] == "2027-01-15"


def test_a_file_nobody_will_answer_holds_up_no_silent_filing(worker):  # noqa: F811
    reader, conn, clock, _, _, _, _ = worker
    queued_filing(conn, "s1", fresh=False, message_id=50, received=clock() - 30 * 86400)
    waiting_file(conn, clock())
    asyncio.run(reader.step())
    assert filings(conn) == [("s1", 0, "queued")]
    conn.execute("UPDATE host_message SET missed_at = ? WHERE kind = 'attachment'", (clock(),))
    asyncio.run(reader.step())
    assert filings(conn) == [("s1", 0, "running")]


def test_a_photo_whose_job_is_always_refused_holds_up_no_silent_filing(worker):  # noqa: F811
    """Only the filing waits beside it: it is tried between the photo's tries, and the photo is found out by that."""
    reader, conn, clock, _, _, _, _ = worker
    launched = []

    async def launch(message):
        refused = conn.execute("SELECT 1 FROM reading WHERE host_message_id = ?", (message,)).fetchone() is not None
        launched.append("photo" if refused else "filing")
        return not refused

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    queued_filing(conn, "s1", fresh=False, message_id=50, received=clock() - 30 * 86400)
    for _ in range(5):
        asyncio.run(reader.step())
        clock.advance(60)
    assert launched[:2] == ["photo", "filing"]


def test_silent_filings_keep_the_archive_pace(worker):  # noqa: F811
    """The final review's I3: the catch-up counts in the archive's turns an hour (#419); what people send does not."""
    reader, conn, clock, _, _, _, _ = worker
    reader.archive_per_hour = 1
    queued_filing(conn, "s1", fresh=False, message_id=50, received=clock() - 30 * 86400)
    queued_filing(conn, "s2", fresh=False, message_id=51, received=clock() - 30 * 86400)
    asyncio.run(reader.step())
    message = conn.execute("SELECT host_message_id FROM filing WHERE state = 'running'").fetchone()[0]
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    assert sorted(state for _, _, state in filings(conn)) == ["done", "queued"]
    queued_filing(conn, "f1", fresh=True, message_id=52, received=clock())
    asyncio.run(reader.step())
    assert ("f1", 1, "running") in filings(conn)
