"""Stage 6: the move file applied once (move/apply.py): reminders, habits and facts, nothing twice."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from klepa_core.move import apply as moving

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
SILENT_FROM = NOW - timedelta(minutes=5)
NOTES = "Prefers short answers. Our car is blue."
SOURCES = {"USER.md": NOTES}


def reminder(job_id, rule, *, start="2026-12-17", at="18:00", until_done=False, old_next=None, who=("owner",)):
    return {
        "job_id": job_id, "name": f"job {job_id}", "fingerprint": "f", "action": "reminder", "reason": "rules",
        "by": "rules", "old_status": "ok",
        "reminder": {"recipients": list(who), "text": f"text of {job_id}", "rule": rule, "start": start, "at": at,
                     "until_done": until_done, "old_next": old_next, "old_status": "ok"},
    }  # fmt: skip


def move_file():
    return {
        "version": 1, "jobs": [], "left_out": [], "old_agents": [], "sources": SOURCES,
        "habits": [{"person": "owner", "kind": "length", "value": "short answers", "quote": "Prefers short answers.",
                    "source": "USER.md"}],
        "facts": [{"person": "owner", "space": "shared", "statement": "the car is blue", "quote": "Our car is blue.",
                   "source": "USER.md"}],
    }  # fmt: skip


ENTRIES = [
    reminder("birthday", {"kind": "yearly", "day": 21, "month": 3}, at="09:00"),
    reminder("dose", {"kind": "monthly", "day": 11}, at="09:00", until_done=True, who=("owner", "member")),
    {"job_id": "old", "name": "job old", "action": "skip", "reason": "disabled", "old_status": "error"},
    {"job_id": "gone", "name": "job gone", "action": "gone", "reason": "no longer in the old Klepa"},
]


def run(cfg, conn, entries=ENTRIES, move=None, sources=SOURCES, now=NOW):
    return moving.apply(cfg, conn, entries, move or move_file(), sources, now=now, silent_from=SILENT_FROM)


def count(conn, sql):
    return conn.execute(sql).fetchone()[0]


def test_apply_creates_reminders_habits_and_facts(core_db):
    cfg, conn, _ = core_db
    applied = run(cfg, conn)
    assert [name for name, *_ in applied.reminders] == ["job birthday", "job dose"]
    assert count(conn, "SELECT COUNT(*) FROM reminder WHERE run_id LIKE 'move:%'") == 2
    assert count(conn, "SELECT COUNT(*) FROM habit WHERE migrated_from = 'USER.md'") == 1
    assert count(conn, "SELECT COUNT(*) FROM fact WHERE migrated_from = 'USER.md'") == 1
    assert (applied.habits, applied.facts) == ({"owner": 1}, {"owner": 1})
    assert applied.skipped == [("job old", "disabled", "error"), ("job gone", "no longer in the old Klepa", None)]


def test_a_fact_moved_to_ones_own_space_was_not_asked_to_be_a_secret(core_db):
    """#1034: a family that moves in would start with many, and each would hold back ordinary sentences."""
    cfg, conn, _ = core_db
    move = move_file()
    move["facts"].append(move["facts"][0] | {"space": "personal:owner"})
    run(cfg, conn, move=move)
    rows = conn.execute("SELECT space_id, by_core FROM fact ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("shared", 0), ("personal:owner", 1)]


def test_apply_twice_creates_once(core_db):
    cfg, conn, _ = core_db
    first = run(cfg, conn)
    again = run(cfg, conn)
    assert count(conn, "SELECT COUNT(*) FROM reminder") == 2
    assert count(conn, "SELECT COUNT(*) FROM habit") == 1
    assert count(conn, "SELECT COUNT(*) FROM fact") == 1
    assert [r[0] for r in again.reminders] == [r[0] for r in first.reminders]
    assert count(conn, "SELECT COUNT(*) FROM move_applied") == 4


def test_a_job_due_while_silent_fires_once_soon(core_db):
    cfg, conn, _ = core_db
    due = (NOW - timedelta(minutes=2)).isoformat()
    entry = reminder("daily", {"kind": "daily"}, at=(NOW - timedelta(minutes=2)).strftime("%H:%M"), old_next=due)
    [(_, _, _, first)] = run(cfg, conn, entries=[entry]).reminders
    assert timedelta(seconds=60) <= first - NOW <= timedelta(seconds=120)
    later = reminder("later", {"kind": "daily"}, at="23:00", old_next=(NOW + timedelta(hours=1)).isoformat())
    [(_, _, _, its_own)] = run(cfg, conn, entries=[later]).reminders
    assert its_own - NOW > timedelta(minutes=30)  # not due while silent: its own time


def test_moved_reminders_never_nag_hourly(core_db):
    cfg, conn, _ = core_db
    run(cfg, conn)
    rows = conn.execute("SELECT until_done, again_every, again_times FROM reminder ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [(0, "day", None), (1, "day", None)]


def test_a_bad_quote_stops_before_anything_is_made(core_db):
    cfg, conn, _ = core_db
    with pytest.raises(moving.ApplyError):
        run(cfg, conn, sources={"USER.md": "the notes changed since"})
    assert count(conn, "SELECT COUNT(*) FROM reminder") == 0
    assert count(conn, "SELECT COUNT(*) FROM habit") == 0


def test_a_reminder_for_two_is_shared_and_moved_as_imported(core_db):
    cfg, conn, _ = core_db
    run(cfg, conn)
    rows = conn.execute("SELECT r.recipients, r.space_id, i.source FROM reminder r JOIN item i ON i.id = r.item_id "
                        "WHERE r.run_id = 'move:dose'").fetchall()  # fmt: skip
    assert [tuple(row) for row in rows] == [('["owner", "member"]', "shared", "import")]


def test_a_job_due_in_the_silence_fires_soon_through_settle(tmp_path, core_db):
    """Final review C1: drafted days before, the old next time comes fresh from the old Klepa at the cut-over."""
    from fakeold import change_job, cron_job, make_old
    from helpers import OWNER
    from klepa_core.move import movefile
    from klepa_core.move.old import OldKlepa

    cfg, conn, _ = core_db
    due = NOW - timedelta(minutes=2)
    job = cron_job("daily", f"{due.astimezone(ZoneInfo(cfg.timezone)):%M %H} * * *", to=OWNER, tz=cfg.timezone)
    old = OldKlepa.open(make_old(tmp_path / "old", jobs=[job], allow=[OWNER]))
    move = movefile.draft(old, cfg, NOW - timedelta(days=3))
    job["state"]["nextRunAtMs"] = int(due.timestamp() * 1000)
    change_job(old.root, job)
    entries = movefile.settle(move, old.jobs(), movefile.people(cfg), cfg.timezone, NOW)
    [(_, _, _, first)] = run(cfg, conn, entries=entries).reminders
    assert timedelta(seconds=60) <= first - NOW <= timedelta(seconds=120)
