"""#93: Core forgets the gateway's sessions itself: delete with the transcript, remove the archive the gateway names,
then reset, so no earlier turn reaches the next one."""

import json
import subprocess

from klepa_core.host import runtime as rt
from klepa_core.host.reference import HostLayout
from klepa_core.host.sessions import forget

KEY = "agent:main:telegram:direct:42"


class Gateway:
    """The CLI's `gateway call` as forget uses it: records each call and answers from a script."""

    def __init__(self, delete=None, *, delete_code=0, reset_code=0):
        self.calls = []
        self.delete = {"ok": True, "key": KEY, "deleted": True, "archived": []} if delete is None else delete
        self.delete_code = delete_code
        self.reset_code = reset_code

    def __call__(self, argv, *, env=None, timeout=600.0, input=None):
        method = argv[argv.index("call") + 1]
        params = json.loads(argv[argv.index("--params") + 1])
        self.calls.append((method, params))
        if method == "sessions.delete":
            return subprocess.CompletedProcess(argv, self.delete_code, json.dumps(self.delete), "")
        return subprocess.CompletedProcess(argv, self.reset_code, json.dumps({"ok": True, "key": KEY}), "")


def setup(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "host")
    sessions = layout.host_dir / "state" / "agents" / "main" / "sessions"
    sessions.mkdir(parents=True)
    return runtime, layout, sessions


def test_forget_deletes_with_the_transcript_removes_its_archive_then_resets(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    archive = sessions / "abc.jsonl.deleted.2026-12-02T07-43-46.788Z.fd84.zst"
    archive.write_bytes(b"pictures")
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(archive)]})
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert gateway.calls == [
        ("sessions.delete", {"key": KEY, "deleteTranscript": True}),
        ("sessions.reset", {"key": KEY, "reason": "reset"}),
    ]
    assert not archive.exists()


def test_forget_never_unlinks_a_path_outside_the_state_folder_or_not_deleted(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    outside = tmp_path / "x.jsonl.deleted.1.zst"
    kept = sessions / "abc.jsonl"
    for path in (outside, kept):
        path.write_bytes(b"keep")
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(outside), str(kept)]})
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert outside.exists()
    assert kept.exists()


def test_a_missing_session_is_still_reset(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    gateway = Gateway({"ok": True, "key": KEY, "deleted": False, "archived": []})  # as the gateway answers it live
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert [method for method, _ in gateway.calls] == ["sessions.delete", "sessions.reset"]


def test_a_failed_delete_is_no_reset_and_fails(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    gateway = Gateway({"ok": False, "error": "gateway closed"}, delete_code=1)
    assert forget(runtime, layout, KEY, run=gateway) is False
    assert [method for method, _ in gateway.calls] == ["sessions.delete"]


def test_a_failed_reset_fails(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    assert forget(runtime, layout, KEY, run=Gateway(reset_code=1)) is False


def test_an_archive_already_gone_is_no_failure(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    gone = sessions / "abc.jsonl.deleted.1.zst"
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(gone)]})
    assert forget(runtime, layout, KEY, run=gateway) is True


# ---- people's sessions, weekly at night ---------------------------------------------------------------------------
DAY = 86_400.0


class Forgets:
    def __init__(self, ok=True):
        self.keys, self.ok = [], ok

    async def __call__(self, key):
        self.keys.append(key)
        return self.ok


def pruner(conn, forgets, clock):
    from klepa_core.host.sessions import SessionPruner

    members = {"owner": (1001, "session-owner"), "member": (1002, "session-member")}
    return SessionPruner(conn, members, forgets, clock=clock)


def forgotten(conn, person):
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (f"session_forgotten:{person}",)).fetchone()
    return None if row is None else float(row[0])


def test_a_session_never_forgotten_is_forgotten_and_the_time_kept(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(), Forgets()
    asyncio.run(pruner(conn, forgets, clock).run("2026-12-02"))
    assert forgets.keys == ["session-owner", "session-member"]
    assert forgotten(conn, "owner") == clock()


def test_one_forgotten_six_days_ago_is_kept_and_seven_days_ago_forgotten(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(), Forgets()
    conn.executemany(
        "INSERT INTO host_setting(key, value) VALUES (?, ?)",
        [("session_forgotten:owner", str(clock() - 6 * DAY)), ("session_forgotten:member", str(clock() - 7 * DAY))],
    )
    asyncio.run(pruner(conn, forgets, clock).run("2026-12-02"))
    assert forgets.keys == ["session-member"]
    assert forgotten(conn, "owner") == clock() - 6 * DAY


def test_a_member_whose_turn_is_live_waits_for_the_next_night(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(), Forgets()
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, registered_at, expires_at) "
        "VALUES ('r1', 'b', 1001, 1001, ?, ?, ?)",
        (clock(), clock(), clock() + 600),
    )
    asyncio.run(pruner(conn, forgets, clock).run("2026-12-02"))
    assert forgets.keys == ["session-member"]
    assert forgotten(conn, "owner") is None


def test_a_failed_forget_keeps_no_time(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock = Clock()
    asyncio.run(pruner(conn, Forgets(ok=False), clock).run("2026-12-02"))
    assert forgotten(conn, "owner") is None


def test_the_nightly_forget_runs_only_with_cores_own_gateway(core_db, monkeypatch):
    """With a reader (Core's own gateway) the daily jobs forget each member's DM session; without one, none."""
    from types import SimpleNamespace

    from helpers import host_peers
    from klepa_core import app
    from klepa_core.app import _daily_jobs
    from klepa_core.host.sessions import PRUNE_AT

    monkeypatch.setattr(app, "_forget", lambda cfg: Forgets())
    cfg, conn, _ = core_db
    backups = SimpleNamespace(daily=None)
    peers = host_peers(cfg, 2**51 + 7)
    own = SimpleNamespace(reader=object(), queue=SimpleNamespace(peers=peers))
    jobs = {job.name: job for job in _daily_jobs(cfg, backups, None, own, conn)}
    assert jobs["forget_sessions"].at == PRUNE_AT
    keys = [key for _, key in jobs["forget_sessions"].run.__self__.members.values()]
    assert keys == [f"agent:main:telegram:direct:{peers.host_id(m.telegram_id)}" for m in cfg.members]
    other = SimpleNamespace(reader=None, queue=SimpleNamespace(peers=peers))
    assert "forget_sessions" not in {job.name for job in _daily_jobs(cfg, backups, None, other, conn)}
