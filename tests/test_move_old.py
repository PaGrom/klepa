"""Stage 6: the old Klepa is read, never changed (klepa_core/move/old.py)."""

import json
import sqlite3
from contextlib import closing

import pytest

from fakeold import cron_job, make_old
from klepa_core.move.old import OldKlepa, OldKlepaError

TOKEN = "123:SYNTHETIC-secret"


def test_jobs_are_read_with_a_fingerprint_that_ignores_runs(tmp_path):
    root = make_old(tmp_path / "old", jobs=[cron_job("a", "0 9 1 5 *", to=1, next_ms=10)])
    [before] = OldKlepa.open(root).jobs()
    assert (before.job_id, before.enabled, before.payload_kind) == ("a", True, "agentTurn")
    assert before.job["schedule"]["expr"] == "0 9 1 5 *"
    assert before.state == {"nextRunAtMs": 10}
    with closing(sqlite3.connect(root / "state" / "openclaw.sqlite")) as conn:
        conn.execute("UPDATE cron_jobs SET state_json = ? WHERE job_id = 'a'", (json.dumps({"lastStatus": "ok"}),))
        conn.commit()
    [ran] = OldKlepa.open(root).jobs()
    assert ran.fingerprint == before.fingerprint
    with closing(sqlite3.connect(root / "state" / "openclaw.sqlite")) as conn:
        conn.execute("UPDATE cron_jobs SET enabled = 0 WHERE job_id = 'a'")
        conn.commit()
    [off] = OldKlepa.open(root).jobs()
    assert off.fingerprint != before.fingerprint


@pytest.mark.parametrize("mode", ["store", "file", "inline"])
def test_the_token_is_read_from_the_store_a_file_or_inline(tmp_path, mode):
    root = make_old(tmp_path / "old", token=TOKEN, token_mode=mode)
    assert OldKlepa.open(root).token() == TOKEN


def test_a_deleted_store_token_is_none(tmp_path):
    root = make_old(tmp_path / "old", token=TOKEN)
    with closing(sqlite3.connect(root / "state" / "openclaw.sqlite")) as conn:
        conn.execute("UPDATE secret_store_entries SET deleted_at_ms = 5")
        conn.commit()
    assert OldKlepa.open(root).token() is None


def test_busy_names_pending_deliveries_and_running_tasks(tmp_path):
    assert OldKlepa.open(make_old(tmp_path / "idle")).busy() == []
    assert len(OldKlepa.open(make_old(tmp_path / "busy", busy=True)).busy()) == 2


def test_members_instructions_sources_and_model(tmp_path):
    root = make_old(
        tmp_path / "old",
        allow=[11, 22],
        workspace_files={"USER.md": "user notes", "MEMORY.md": "memory notes"},
        instructions={22: "be brief"},
        primary="openai/gpt-test",
    )
    old = OldKlepa.open(root)
    assert old.allowed_ids() == [11, 22]
    assert old.instructions() == {22: "be brief"}
    assert old.workspace() == tmp_path / "vault"
    assert old.sources() == {"USER.md": "user notes", "MEMORY.md": "memory notes", "instructions:22": "be brief"}
    assert old.primary_model() == "openai/gpt-test"


def test_the_old_database_is_opened_read_only(tmp_path):
    root = make_old(tmp_path / "old", jobs=[cron_job("a", "0 9 * * *", to=1)])
    path = root / "state" / "openclaw.sqlite"
    before = path.read_bytes()
    old = OldKlepa.open(root)
    old.jobs()
    old.token()
    old.busy()
    with pytest.raises(sqlite3.OperationalError), old.connect() as conn:
        conn.execute("DELETE FROM cron_jobs")
    assert path.read_bytes() == before


def test_no_old_klepa_is_an_error(tmp_path):
    with pytest.raises(OldKlepaError):
        OldKlepa.open(tmp_path / "nothing")
