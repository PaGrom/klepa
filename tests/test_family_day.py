"""#1040: a day made out of a moment is the family's day, not UTC's."""

import io
import tarfile
import time
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER, Clock, arrival, host_peers, job_of, record
from klepa_core import filing, matters, restore
from klepa_core.events import EventLog
from klepa_core.host.queue import HostQueue
from klepa_core.knowledge import Knowledge
from klepa_core.locale import load_locale
from klepa_core.processing import archives
from test_filing_turn import fb, fcall  # noqa: F401  (fixture)
from test_plan_tools import box, mem  # noqa: F401  (fixtures)
from test_receipt_pays_bill import a_receipt, december_paid
from test_tools import issue, signed, store

FAR = ZoneInfo("Asia/Tokyo")  # nine hours ahead of UTC, all the year
HALF_PAST_MIDNIGHT = "2027-01-14T15:30:00.000+00:00"  # there: 15 January, 00:30


@pytest.mark.parametrize(
    ("received", "zone", "day"),
    [
        (HALF_PAST_MIDNIGHT, FAR, "2027-01-15"),
        ("2027-01-14T23:30:00Z", ZoneInfo("Europe/Berlin"), "2027-01-15"),
        ("2027-07-14T22:30:00", ZoneInfo("Europe/Berlin"), "2027-07-15"),  # summer; no offset is UTC
        ("2027-01-15T04:30:00Z", ZoneInfo("America/New_York"), "2027-01-14"),
        ("2027-01-15 and more", FAR, "2027-01-15"),  # no moment: what is written
    ],
)
def test_the_day_a_record_came(received, zone, day):
    assert matters.day_of(received, zone) == day


@pytest.mark.parametrize("tool", ["search", "get"])
def test_the_tools_give_a_records_day_in_the_familys_zone(mem, tool):  # noqa: F811
    tools = mem[0]
    tools.knowledge.zone = FAR
    issue(tools.conn, OWNER, "run-1")
    store(tools.conn, "ev-1", "owner", "Heating.pdf", received=HALF_PAST_MIDNIGHT)
    for nth in (1, 2):
        tools.conn.execute(
            "INSERT INTO arrival(ingest_key, evidence_id, received_at, authenticated_subject) "
            "VALUES (?, 'ev-1', ?, 'owner')",
            (f"k{nth}", HALF_PAST_MIDNIGHT),
        )
    answer = tools.call(tool, signed(tool, {"id": "ev-1"} if tool == "get" else {"query": "Heating"}, call_id="c1"))
    assert "2027-01-15" in str(answer)
    assert "2027-01-14" not in str(answer)


def test_a_document_sent_again_is_kept_since_the_familys_day(core_db):
    cfg, conn, journal = core_db
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=Clock())
    queue.knowledge = Knowledge(conn, EventLog(conn), zone=FAR)
    record(conn, "ev1", chat_id=OWNER, message_id=10, kind="voice", caption="remind me")
    conn.execute("UPDATE arrival SET received_at = ? WHERE evidence_id = 'ev1'", (HALF_PAST_MIDNIGHT,))
    job_of(conn, "ev1", "voice", "done", "buy milk")
    arrival(conn, "ev1", chat_id=OWNER, message_id=20, caption="again", received_at="2027-01-20T09:00:00Z")
    assert queue.enqueue_attachment(OWNER, [(2, 20, "ev1")]) is not None
    row = conn.execute("SELECT * FROM host_message ORDER BY id DESC LIMIT 1").fetchone()
    assert "kept since 2027-01-15" in queue.message_of(row)["text"]


@pytest.mark.parametrize("matter", [False, True])
def test_a_filing_is_told_the_familys_day_of_a_payment(fb, matter):  # noqa: F811
    """In the bill's own line, loose or in a thing, and in the one of the same sum."""
    conn = fb[0].conn
    item, _, december = december_paid(fb)
    if matter:
        thing = fcall(fb, "matter", {"title": "Heating"}, run_id="fil-bill1")["id"]
        conn.execute("UPDATE item SET matter_id = ? WHERE id = ?", (int(thing[1:]), int(item[1:])))
    conn.execute("UPDATE item_done SET done_at = ?", (datetime(2027, 1, 14, 15, 30, tzinfo=UTC).timestamp(),))
    text = filing.filing_text(conn, a_receipt(fb), {"owner": "Owner", "member": "Member"}, date(2027, 1, 15), FAR)
    assert f"marked paid already: {december} (3202) on 2027-01-15" in text
    assert "paid by klepa:owner on 2027-01-15" in text
    assert ("Open things:\n- none" not in text) is matter
    assert "2027-01-14" not in text


def test_the_report_of_a_restore_names_the_familys_hour():
    report = restore.Report(epoch=1, generation=3, snapshot_at=HALF_PAST_MIDNIGHT, window_hours=7)
    assert "2027-01-15 00:30" in restore.report_text(load_locale("en"), report, {}, FAR)


def test_the_day_of_a_file_in_a_tar_is_the_macs(tmp_path, monkeypatch):
    """As in a zip, which keeps the hour of the clock and no zone."""
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        with tarfile.open(tmp_path / "a.tar", "w") as archive:
            info = tarfile.TarInfo("photo.heic")
            info.size, info.mtime = 3, datetime(2027, 1, 14, 15, 30, tzinfo=UTC).timestamp()
            archive.addfile(info, io.BytesIO(b"abc"))
        assert archives.main([str(tmp_path / "a.tar"), str(tmp_path / "out")]) == 0
        assert "photo.heic\t3\t2027-01-15" in (tmp_path / "out").read_text()
    finally:
        monkeypatch.undo()
        time.tzset()
