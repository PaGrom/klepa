import errno
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from helpers import BASE_CONFIG
from klepa_core import db, health
from klepa_core.documents import DocumentsFolder
from klepa_core.health import Health, Probe, check_documents, probe_documents
from klepa_core.journal import InboundJournal
from klepa_core.watchdog import STATE_NAME


def test_probe_writes_reads_lists_and_cleans_up(tmp_path):
    assert probe_documents(tmp_path) == Probe(True)
    assert list(tmp_path.iterdir()) == []


def test_probe_never_creates_a_missing_folder(tmp_path):
    missing = tmp_path / "gone"
    probe = probe_documents(missing)
    assert (probe.ok, probe.code) == (False, errno.ENOENT)
    assert not missing.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="file modes do not stop root")
def test_probe_reports_a_denied_folder(tmp_path):
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        probe = probe_documents(folder)
    finally:
        folder.chmod(0o700)
    assert (probe.ok, probe.error, probe.label) == (False, "PermissionError", "PermissionError: EACCES")


def test_overlapping_probes_do_not_collide(tmp_path, monkeypatch):
    barrier = threading.Barrier(2, timeout=5)
    write_exclusive = health.write_exclusive

    def write_then_wait(directory, name, data):
        path = write_exclusive(directory, name, data)
        barrier.wait()  # both probes have written their files before either reads, lists or removes
        return path

    monkeypatch.setattr(health, "write_exclusive", write_then_wait)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(probe_documents, [tmp_path, tmp_path])) == [Probe(True), Probe(True)]
    assert list(tmp_path.iterdir()) == []


async def test_a_folder_that_does_not_answer_is_unavailable(tmp_path, monkeypatch):
    release = threading.Event()

    def hanging(folder):
        release.wait()
        return Probe(True)

    monkeypatch.setattr(health, "probe_documents", hanging)
    try:
        probe = await check_documents(DocumentsFolder(tmp_path, timeout=0.2))
    finally:
        release.set()
    assert (probe.ok, probe.error, probe.code) == (False, "DocumentsTimeout", errno.ETIMEDOUT)


def utc(day: int, hour: int) -> str:
    return f"2026-10-{day:02d}T{hour:02d}:00:00.000+00:00"


@pytest.fixture
def health_check(make_config, tmp_path):
    text = BASE_CONFIG.replace('snapshot_at = "off"', 'snapshot_at = "03:30"')
    cfg = make_config(text=text.replace('full_path_at = "off"', 'full_path_at = "03:50"'))
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    journal = InboundJournal(tmp_path / "inbound.db")
    now = [datetime(2026, 10, 5, 9, 0, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()]  # 07:00 UTC
    probes = {"disk": [50 * 10**9], "sleep": [True]}
    checker = Health(
        cfg,
        conn,
        journal,
        clock=lambda: now[0],
        disk_free=lambda path: probes["disk"][0],
        sleep_disabled=lambda: probes["sleep"][0],
    )
    checker.probes = probes  # type: ignore[attr-defined]
    return checker, conn, journal, now


def add_snapshot(conn, generation, created_at, integrity="ok"):
    conn.execute(
        "INSERT INTO snapshot(generation, day, created_at, sha256, size, integrity) VALUES (?, ?, ?, ?, 10, ?)",
        (generation, created_at[:10], created_at, "a1b2c3d4" + "0" * 56, integrity),
    )


def test_fresh_install_is_all_good(health_check):
    checker, _, _, _ = health_check
    text, ok = checker.line(Probe(True))
    assert ok
    assert text.startswith("✅ All good")
    assert "last intake: none yet" in text
    assert "snapshot: none yet" in text


def test_line_reports_intake_snapshot_and_problems(health_check):
    checker, conn, journal, now = health_check
    journal.append_batch([{"update_id": 1}], "2026-10-05T06:30:00.000+00:00")
    add_snapshot(conn, 3, utc(5, 1))
    text, ok = checker.line(Probe(True))
    assert ok
    assert "last intake: 2026-10-05 08:30" in text
    assert "#3 a1b2c3d4 (ok)" in text
    text, ok = checker.line(Probe(False, "PermissionError", errno.EACCES))
    assert not ok
    assert text.startswith("⚠️ Needs attention")
    assert "unavailable (PermissionError: EACCES)" in text
    now[0] += 3 * 24 * 3600  # the snapshot is three days old
    assert checker.line(Probe(True))[1] is False


def test_no_snapshot_two_days_after_the_first_start_needs_attention(health_check):
    checker, conn, _, _ = health_check
    conn.execute("INSERT INTO event_log(at, kind, data) VALUES (?, 'core_started', '{}')", (utc(4, 7),))
    assert checker.line(Probe(True))[1] is True  # one day after the first start: not yet
    conn.execute("DELETE FROM event_log")
    conn.execute("INSERT INTO event_log(at, kind, data) VALUES (?, 'core_started', '{}')", (utc(2, 7),))
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "snapshot: none yet" in text


def test_a_broken_newest_snapshot_needs_attention(health_check):
    checker, conn, _, _ = health_check
    add_snapshot(conn, 1, utc(4, 1))
    add_snapshot(conn, 2, utc(5, 1), integrity="row 3 missing from index")
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "#2 a1b2c3d4 (row 3 missing from index)" in text


def test_only_recent_unconfirmed_sends_and_copy_conflicts_count(health_check):
    checker, conn, _, _ = health_check
    add_snapshot(conn, 1, utc(5, 1))

    def unknown(key, updated_at):
        conn.execute(
            "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, created_at, updated_at) "
            "VALUES (?, 'core', 'sendMessage', 1, '{}', 'UNKNOWN', ?, ?)",
            (key, updated_at, updated_at),
        )

    unknown("old", utc(2, 7))  # three days ago: already reported in earlier lines
    assert checker.line(Probe(True))[1] is True
    unknown("new", utc(5, 6))
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "unconfirmed sends in 48 h: 1" in text
    conn.execute("DELETE FROM outbound")
    conn.execute(
        """INSERT INTO evidence(id, space_id, kind, received_at, channel, chat_id, message_id, update_id,
               authenticated_subject, ingest_key, state, copy_state)
           VALUES ('ev1', 'shared', 'file', 't', 'telegram', 1, 1, 1, 'owner', 'k', 'stored', 'failed')"""
    )
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "copy conflicts: 1" in text


def test_line_carries_no_family_data(health_check):
    checker, conn, _, _ = health_check
    conn.execute(
        """INSERT INTO evidence(id, space_id, kind, original_name, received_at, channel, chat_id, message_id,
               update_id, authenticated_subject, ingest_key, state, caption)
           VALUES ('ev1', 'shared', 'file', 'Secret-diagnosis.pdf', 't', 'telegram', 1, 1, 1, 'owner', 'k',
                   'stored', 'just for me')"""
    )
    text, _ = checker.line(Probe(True))
    assert "Secret" not in text
    assert "just for me" not in text
    assert "waiting to copy: 1" in text


def test_a_probe_file_left_by_a_stopped_core_is_cleaned_up(tmp_path):
    stale = tmp_path / ".klepa-probe-0123456789abcdef"  # Core was stopped while its probe hung
    stale.write_bytes(b"left behind")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    keep = tmp_path / "Shared"
    keep.mkdir()
    assert probe_documents(tmp_path) == Probe(True)
    assert list(tmp_path.iterdir()) == [keep]


def test_the_line_names_the_hosts_state_and_only_running_is_good(health_check):
    checker, _, _, _ = health_check
    assert "host: not connected" in checker.line(Probe(True))[0]
    checker.host_state = lambda: "host_running"
    text, ok = checker.line(Probe(True))
    assert ok
    assert "✅ All good · host: running · " in text
    for state, words in (("host_stopped", "stopped"), ("host_paused", "paused"), ("host_starting", "starting")):
        checker.host_state = lambda state=state: state
        text, ok = checker.line(Probe(True))
        assert not ok
        assert f"host: {words}" in text


def test_the_daily_line_shows_when_the_watchdog_last_ran(health_check):
    checker, _, _, now = health_check
    state = checker.cfg.data_dir / STATE_NAME
    text, ok = checker.line(Probe(True))
    assert ok
    assert "watchdog: not run yet" in text
    state.write_text(json.dumps({"last_run": now[0] - 240}))
    text, ok = checker.line(Probe(True))
    assert ok
    assert "watchdog: 4 min ago" in text
    state.write_text(json.dumps({"last_run": now[0] - 1200}))
    text, ok = checker.line(Probe(True))
    assert not ok
    assert text.startswith("⚠️")
    assert "watchdog: 20 min ago" in text
    state.write_text("{")
    assert "watchdog: not run yet" in checker.line(Probe(True))[0]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds")


def test_the_line_counts_unprocessed_updates_and_stuck_jobs(health_check):
    checker, conn, journal, now = health_check
    journal.append_batch([{"update_id": 1, "message": {}}], _iso(now[0] - 7200))
    journal.append_batch([{"update_id": 2, "message": {}}], _iso(now[0] - 600))
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "unprocessed: 1" in text
    journal.mark(1, "done")
    text, ok = checker.line(Probe(True))
    assert ok
    assert "unprocessed: 0" in text

    def job(evidence_id: str, state: str, created: float, started: float | None) -> None:
        conn.execute(
            "INSERT INTO evidence(id, space_id, kind, received_at, channel, chat_id, message_id, update_id, "
            "authenticated_subject, ingest_key, state) VALUES (?, 'shared', 'file', 't', 'telegram', 1, ?, 1, "
            "'owner', ?, 'processed')",
            (evidence_id, abs(hash(evidence_id)) % 100000, evidence_id),
        )
        conn.execute(
            "INSERT INTO job(evidence_id, kind, state, created_at, started_at) VALUES (?, 'pdf', ?, ?, ?)",
            (evidence_id, state, created, started),
        )

    job("a", "running", now[0] - 3600, now[0] - 3600)
    job("b", "queued", now[0] - 3600, None)
    assert checker.line(Probe(True))[1]
    job("c", "running", now[0] - 8 * 3600, now[0] - 7 * 3600)
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "stuck readings: 1" in text
    job("d", "queued", now[0] - 25 * 3600, None)
    assert "stuck readings: 2" in checker.line(Probe(True))[0]


def test_low_disk_needs_attention(health_check):
    checker, _, _, _ = health_check
    text, ok = checker.line(Probe(True))
    assert ok
    assert "disk: 50 GB free" in text
    checker.probes["disk"][0] = 4 * 10**9 + 999
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "disk: 4 GB free" in text
    checker.probes["disk"][0] = None
    text, ok = checker.line(Probe(True))
    assert ok
    assert "disk: unknown" in text


def test_sleep_allowed_needs_attention(health_check):
    checker, _, _, _ = health_check
    text, ok = checker.line(Probe(True))
    assert ok
    assert "Mac sleep: disabled" in text
    checker.probes["sleep"][0] = False
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "Mac sleep: allowed" in text


def test_an_unknown_sleep_setting_does_not_need_attention(health_check):
    checker, _, _, _ = health_check
    checker.probes["sleep"][0] = None
    text, ok = checker.line(Probe(True))
    assert ok
    assert "Mac sleep: unknown" in text


def test_sleep_disabled_parses_pmset():
    assert health.parse_sleep_disabled("System-wide power settings:\n SleepDisabled\t\t1\n") is True
    assert health.parse_sleep_disabled(" SleepDisabled\t\t0\n") is False
    assert health.parse_sleep_disabled("Currently in use:\n sleep 1\n") is None


def test_sleep_probe_survives_a_missing_or_hanging_pmset(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("pmset")

    monkeypatch.setattr(health.subprocess, "run", missing)
    assert health.sleep_disabled() is None

    def hanging(*args, **kwargs):
        raise health.subprocess.TimeoutExpired("pmset", 5)

    monkeypatch.setattr(health.subprocess, "run", hanging)
    assert health.sleep_disabled() is None


def test_the_line_shows_the_privacy_head(health_check):
    """Stage 4c part 4A: the owner reads the journal's head off the daily line, to type it at a restore."""
    from klepa_core.db import transaction
    from klepa_core.privacy import PrivacyJournal

    checker, conn, _, _ = health_check
    assert "privacy: #0 00000000" in checker.line(Probe(True))[0]
    journal = PrivacyJournal(conn, b"k" * 32)
    with transaction(conn):
        journal.record("hide", "fact:a", "shared", "owner")
    text, _ = checker.line(Probe(True))
    assert f"privacy: #1 {journal.head()['hash'][:8]}" in text


def test_the_line_shows_the_daily_full_path(health_check):
    """Stage 4c: the full path's last result; a failure needs attention."""
    from klepa_core.selfcheck import record_result

    checker, conn, _, now = health_check
    assert "full path: none yet" in checker.line(Probe(True))[0]
    record_result(conn, now[0] - 3600, "ok", None, 4.2)
    text, ok = checker.line(Probe(True))
    assert ok
    assert "full path: ok 2026-10-05 08:00" in text
    record_result(conn, now[0], "failed", "find", 3.0)
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "full path: failed at search" in text


def test_a_full_path_that_waited_three_nights_in_a_row_needs_attention(health_check):
    """#163 minor: one or two busy nights are fine; three in a row mean the readers never get to it."""
    from klepa_core.selfcheck import record_result

    checker, conn, _, now = health_check
    record_result(conn, now[0] - 3600, "waited", None, 1800.0, waited_runs=2)
    text, ok = checker.line(Probe(True))
    assert ok
    assert "full path: waited for the queue ·" in text + " ·"
    record_result(conn, now[0] - 3600, "waited", None, 1800.0, waited_runs=3)
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "full path: waited for the queue 3 nights in a row" in text


def test_a_full_path_result_older_than_two_days_needs_attention(health_check):
    """#163 minor: a last `ok` from days ago means the check stopped running; it must not look fine."""
    from klepa_core.selfcheck import record_result

    checker, conn, _, now = health_check
    record_result(conn, now[0] - 47 * 3600, "ok", None, 4.2)
    assert checker.line(Probe(True))[1]
    record_result(conn, now[0] - 49 * 3600, "ok", None, 4.2)
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "full path: not run since 2026-10-03 08:00" in text


def test_a_full_path_turned_off_is_shown_as_off(health_check):
    """#163 minor: with `full_path_at = "off"` an old result is neither shown as current nor an alarm."""
    import dataclasses

    from klepa_core.selfcheck import record_result

    checker, conn, _, now = health_check
    record_result(conn, now[0] - 49 * 3600, "ok", None, 4.2)
    checker.cfg = dataclasses.replace(checker.cfg, full_path_at=None)
    text, ok = checker.line(Probe(True))
    assert ok
    assert "full path: off" in text


def test_the_line_counts_forgets_that_are_not_through_and_stays_good(health_check):
    """#627: the owner sees that they are there; nothing is broken, so the line calls nobody."""
    checker, conn, _, _ = health_check
    assert "forgets" not in checker.line(Probe(True))[0]
    conn.execute(
        "INSERT INTO note_forget(item, asker, agent, state, created_at, changed_at) "
        "VALUES ('fact:1', 'owner', 'm1', 'failed', 0, 0)"
    )
    text, ok = checker.line(Probe(True))
    assert ok
    assert text.endswith("forgets not fully cleared from the notes: 1")


def test_the_line_names_who_blocked_the_bot(health_check):
    """Fenced delivery closed (2026-12-06): a member whose reminders no longer reach her needs attention."""
    from klepa_core.blocked import clear, mark

    checker, conn, _, _ = health_check
    assert "bot blocked by: nobody" in checker.line(Probe(True))[0]
    mark(conn, 222222, "member")
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "bot blocked by: Member" in text
    clear(conn, 222222)
    assert checker.line(Probe(True))[1]


def test_the_line_counts_unread_originals_and_undelivered_sends(health_check):
    """#398: an original whose reading failed, and a message Telegram refused, need attention, by count only."""
    checker, conn, _, _ = health_check
    add_snapshot(conn, 1, utc(5, 1))
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, received_at, channel, chat_id, message_id, update_id, "
        "authenticated_subject, ingest_key, state) VALUES ('ev1', 'shared', 'file', 'Secret.pdf', 't', 'telegram', 1, "
        "1, 1, 'owner', 'k', 'failed')"
    )
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "not read: 1" in text
    assert "Secret" not in text
    conn.execute("UPDATE evidence SET state = 'processed'")

    def failed(key, error, updated_at, bot="family"):
        conn.execute(
            "INSERT INTO outbound(idempotency_key, origin, method, chat_id, payload, state, last_error, bot, "
            "created_at, updated_at) VALUES (?, 'core', 'sendMessage', 1, '{}', 'FAILED', ?, ?, ?, ?)",
            (key, error, bot, updated_at, updated_at),
        )

    failed("blocked", "blocked", utc(5, 6))  # its own alert, and the line names who blocked the bot
    failed("withdrawn", "withdrawn", utc(5, 6))  # taken back on purpose
    failed("old", "400", utc(2, 7))  # three days ago: already in earlier lines
    failed("service", "400", utc(5, 6), bot="service")  # the owner's own System tab, not a family message
    text, ok = checker.line(Probe(True))
    assert ok, text
    assert "not delivered in 48 h: 0" in text
    failed("new", "NotSent", utc(5, 6))
    text, ok = checker.line(Probe(True))
    assert not ok
    assert "not delivered in 48 h: 1" in text
