"""Stage 4c: the daily full path in the `test` space (the spec's self-checks): a test file is saved, read, found
and deleted, through the live job queue and the live index."""

import asyncio
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from helpers import Clock
from klepa_core.events import EventLog
from klepa_core.processing.jobs import Jobs
from klepa_core.processing.readers import Pages
from klepa_core.selfcheck import FullPath, check_pdf, last_result

TOKEN = re.compile(rb"klepacheck[0-9a-f]{12}")
PDFTOTEXT = shutil.which("pdftotext") or next((p for p in ["/opt/homebrew/bin/pdftotext"] if Path(p).exists()), None)


@pytest.mark.skipif(PDFTOTEXT is None, reason="needs pdftotext")
def test_the_test_pdf_holds_its_token_as_text(tmp_path):
    path = tmp_path / "t.pdf"
    path.write_bytes(check_pdf("klepacheck0123456789ab"))
    out = subprocess.run([PDFTOTEXT, str(path), "-"], capture_output=True, check=True).stdout.decode()
    assert "klepacheck0123456789ab" in out


@pytest.fixture
def scene(core_db, tmp_path):
    cfg, conn, _ = core_db
    clock = Clock(1_800_000_000.0)
    events = EventLog(conn)
    jobs = Jobs(conn, events)
    check = FullPath(conn, jobs, cfg.incoming_dir, events, alerts_of(cfg, conn), "owner", clock=clock, timeout=1.0,
                     poll=0.01)  # fmt: skip
    return cfg, conn, jobs, check


def alerts_of(cfg, conn):
    sent = []

    class Recorder:
        def raise_(self, name, **fields):
            sent.append((name, fields))
            return True

    recorder = Recorder()
    recorder.sent = sent
    return recorder


def worker(conn, jobs, incoming_dir, *, text=None, fail=False):
    """Stands in for the documents worker: claims the job and ends it as the reader would."""

    async def run():
        while True:
            job = jobs.claim()
            if job is None:
                await asyncio.sleep(0.01)
                continue
            if fail:
                conn.execute("UPDATE job SET state = 'failed', error = 'reader' WHERE id = ?", (job.id,))
                return
            path = conn.execute("SELECT incoming_path FROM evidence WHERE id = ?", (job.evidence_id,)).fetchone()[0]
            token = TOKEN.search((incoming_dir / path).read_bytes()).group().decode()
            jobs.done(job, Pages([text if text is not None else f"Klepa self-check {token}"], "pdftotext test"))
            return

    return run


def run_with(check, work=None):
    async def scene():
        task = asyncio.create_task(work()) if work else None
        await check.run("2027-01-15")
        if task is not None:
            task.cancel()

    asyncio.run(scene())


def left(conn):
    return conn.execute("SELECT COUNT(*) FROM evidence WHERE space_id = 'test'").fetchone()[0]


def test_a_full_path_saves_reads_finds_and_deletes(scene):
    cfg, conn, jobs, check = scene
    run_with(check, worker(conn, jobs, cfg.incoming_dir))
    result = last_result(conn)
    assert (result["result"], result["step"]) == ("ok", None)
    assert left(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM evidence_fts").fetchone()[0] == 0
    assert not list((cfg.incoming_dir / "_test").glob("*"))
    assert check.alerts.sent == []


def test_a_failed_reading_is_an_alert_and_cleaned_up(scene):
    cfg, conn, jobs, check = scene
    run_with(check, worker(conn, jobs, cfg.incoming_dir, fail=True))
    assert (last_result(conn)["result"], last_result(conn)["step"]) == ("failed", "read")
    assert check.alerts.sent == [("full_path_failed", {"step": "read"})]
    assert left(conn) == 0


def test_a_text_without_the_token_fails_the_search(scene):
    cfg, conn, jobs, check = scene
    run_with(check, worker(conn, jobs, cfg.incoming_dir, text="something else"))
    assert (last_result(conn)["result"], last_result(conn)["step"]) == ("failed", "find")
    assert left(conn) == 0


def test_a_busy_queue_is_waited_for_without_an_alert(scene):
    _, conn, _, check = scene
    run_with(check)  # no worker: the job stays queued
    assert last_result(conn)["result"] == "waited"
    assert check.alerts.sent == []
    assert left(conn) == 0


def test_a_record_a_cut_short_check_left_is_swept_first(scene):
    cfg, conn, jobs, check = scene
    run_with(check)  # waited, cleaned
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, disk_name, incoming_path, mime, size, sha256, "
        "received_at, channel, chat_id, message_id, update_id, authenticated_subject, ingest_key, state, copy_state, "
        "tags) VALUES ('old', 'test', 'file', 't.pdf', 't.pdf', '_test/old.pdf', 'application/pdf', 1, 'x', 't', "
        "'core', 0, 0, 0, 'owner', 'selfcheck:old', 'stored', 'none', '[\"test\"]')"
    )
    jobs.add("old", "pdf")
    run_with(check, worker(conn, jobs, cfg.incoming_dir))
    assert last_result(conn)["result"] == "ok"
    assert left(conn) == 0


def test_the_full_path_is_a_daily_job_when_core_reads(scene):
    import dataclasses
    from types import SimpleNamespace

    from klepa_core.app import _daily_jobs
    from klepa_core.selfcheck import RUN_AT

    cfg, conn, _, check = scene
    assert cfg.full_path_at is None  # the tests' config has it off
    cfg = dataclasses.replace(cfg, full_path_at=RUN_AT)
    backups = SimpleNamespace(daily=None)
    jobs = {job.name: job for job in _daily_jobs(cfg, backups, None, None, conn, full_path=check)}
    assert jobs["full_path"].at == RUN_AT
    assert jobs["full_path"].run == check.run
    assert "full_path" not in {job.name for job in _daily_jobs(cfg, backups, None, None, conn)}


def test_the_full_path_runs_at_0350_by_default(make_config):
    from helpers import BASE_CONFIG
    from klepa_core.selfcheck import RUN_AT

    assert make_config(text=BASE_CONFIG.replace('full_path_at = "off"\n', "")).full_path_at == RUN_AT


# ---- the final review's findings ------------------------------------------------------------------------------------
def test_the_full_path_runs_after_the_other_daily_jobs(scene):
    """I1: a full path waiting on a busy queue must not hold back the snapshot or the daily line."""
    import dataclasses
    from types import SimpleNamespace

    from klepa_core.app import _daily_jobs
    from klepa_core.selfcheck import RUN_AT

    cfg, conn, _, check = scene
    cfg = dataclasses.replace(cfg, full_path_at=RUN_AT, snapshot_at=RUN_AT)
    names = [job.name for job in _daily_jobs(cfg, SimpleNamespace(daily=None), None, None, conn, full_path=check)]
    assert names[-1] == "full_path"
    assert "snapshot" in names


def test_a_reading_claimed_just_before_the_queue_deadline_has_its_own_time(scene):
    """I2: the queue was busy until just before the deadline; the reading itself was quick. Not a failure."""
    cfg, conn, jobs, _ = scene
    check = FullPath(conn, jobs, cfg.incoming_dir, EventLog(conn), alerts_of(cfg, conn), "owner", timeout=0.2,
                     poll=0.01, read_timeout=2.0)  # fmt: skip

    async def late_worker():
        await asyncio.sleep(0.15)
        job = jobs.claim()
        await asyncio.sleep(0.2)  # past the queue's deadline while running
        path = conn.execute("SELECT incoming_path FROM evidence WHERE id = ?", (job.evidence_id,)).fetchone()[0]
        token = TOKEN.search((cfg.incoming_dir / path).read_bytes()).group().decode()
        jobs.done(job, Pages([f"Klepa self-check {token}"], "pdftotext test"))

    run_with(check, late_worker)
    assert last_result(conn)["result"] == "ok"
    assert check.alerts.sent == []


def test_a_delete_that_breaks_is_a_failure_with_an_alert(scene, monkeypatch):
    """I3: an error while deleting is recorded and alerted, not left as yesterday's ok."""
    cfg, conn, jobs, check = scene

    def broken(record):
        raise OSError("busy")

    monkeypatch.setattr(check, "_delete", broken)
    run_with(check, worker(conn, jobs, cfg.incoming_dir))
    assert (last_result(conn)["result"], last_result(conn)["step"]) == ("failed", "delete")
    assert [name for name, _ in check.alerts.sent] == ["full_path_failed"]


@pytest.mark.skipif(PDFTOTEXT is None, reason="needs pdftotext")
def test_the_test_pdf_is_a_text_page_not_a_scan(tmp_path):
    """I4: the page has enough letters for the reader to take it as text, as a normal text PDF."""
    from klepa_core.processing.readers import MIN_PAGE_LETTERS, _letters

    path = tmp_path / "t.pdf"
    path.write_bytes(check_pdf("klepacheck0123456789ab"))
    out = subprocess.run([PDFTOTEXT, "-layout", str(path), "-"], capture_output=True, check=True).stdout.decode()
    assert _letters(out.strip()) >= MIN_PAGE_LETTERS


def test_the_alert_names_the_step_in_the_family_language(scene):
    """M1 (graded up): the alert's step is a word of the locale, as in the daily line."""
    cfg, conn, jobs, _ = scene
    check = FullPath(conn, jobs, cfg.incoming_dir, EventLog(conn), alerts_of(cfg, conn), "owner", timeout=1.0,
                     poll=0.01, locale=cfg.locale)  # fmt: skip
    run_with(check, worker(conn, jobs, cfg.incoming_dir, fail=True))
    assert check.alerts.sent == [("full_path_failed", {"step": cfg.locale.service_text("full_path_step_read")})]


def test_waits_in_a_row_are_counted_until_a_run_gets_through(scene):
    """#163 minor: a queue that is busy every night must reach the daily line, so the waits are counted."""
    cfg, conn, jobs, check = scene
    for runs in (1, 2, 3):
        run_with(check)  # no worker: the job stays queued
        assert (last_result(conn)["result"], last_result(conn)["waited_runs"]) == ("waited", runs)
    run_with(check, worker(conn, jobs, cfg.incoming_dir))
    assert (last_result(conn)["result"], last_result(conn)["waited_runs"]) == ("ok", 0)


def test_a_failed_reading_goes_through_the_real_jobs_and_alerts(scene):
    """#163 minor: the real `Jobs.failed` and `Alerts`, not stand-ins: the alert is queued for the owner."""
    from helpers import OWNER
    from klepa_core.alerts import Alerts
    from klepa_core.gatekeeper.outbox import Outbox

    cfg, conn, jobs, _ = scene
    events = EventLog(conn)
    conn.execute("INSERT INTO service_binding(person_id, chat_id, bound_at) VALUES ('owner', ?, 't')", (OWNER,))
    alerts = Alerts(conn, Outbox(conn, None, events, bot="service"), events, cfg.locale)
    check = FullPath(conn, jobs, cfg.incoming_dir, events, alerts, "owner", timeout=1.0, poll=0.01,
                     locale=cfg.locale)  # fmt: skip

    async def fails():
        while (job := jobs.claim()) is None:
            await asyncio.sleep(0.01)
        jobs.failed(job, "reader")

    run_with(check, fails)
    assert (last_result(conn)["result"], last_result(conn)["step"]) == ("failed", "read")
    assert conn.execute("SELECT COUNT(*) FROM alert_state WHERE class = 'full_path_failed'").fetchone()[0] == 1
    step = cfg.locale.service_text("full_path_step_read")
    texts = [row[0] for row in conn.execute("SELECT payload FROM outbound WHERE bot = 'service'")]
    assert any(step in text for text in texts)
    assert left(conn) == 0


def test_the_release_check_is_a_daily_job_with_a_service_bot(scene):
    import dataclasses
    from datetime import time
    from types import SimpleNamespace

    from klepa_core.app import _daily_jobs

    cfg, conn, _, _ = scene
    cfg = dataclasses.replace(cfg, release_check_at=time(10, 30))
    backups = SimpleNamespace(daily=None)
    bot = SimpleNamespace(send_daily_line=None, check_releases=object())
    jobs = {job.name: job for job in _daily_jobs(cfg, backups, bot, None, conn)}
    assert jobs["release_check"].at == time(10, 30)
    assert jobs["release_check"].run is bot.check_releases
    assert "release_check" not in {job.name for job in _daily_jobs(cfg, backups, None, None, conn)}
