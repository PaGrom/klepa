"""#93: Core forgets the gateway's sessions itself: delete with the transcript, remove the archive the gateway names,
then reset, so no earlier turn reaches the next one."""

import json
import shutil
import subprocess
import time

from klepa_core.host import runtime as rt
from klepa_core.host.reference import HostLayout
from klepa_core.host.sessions import drop_old_copies, forget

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


def test_an_answer_that_is_not_ok_fails_with_no_reset(tmp_path):
    runtime, layout, _ = setup(tmp_path)
    gateway = Gateway({"ok": False, "error": "refused"})  # exit code 0, as a gateway call may answer
    assert forget(runtime, layout, KEY, run=gateway) is False
    assert [method for method, _ in gateway.calls] == ["sessions.delete"]


def test_an_archive_that_cannot_be_removed_fails_with_no_reset(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    stuck = sessions / "abc.jsonl.deleted.1.zst"
    stuck.mkdir()  # unlink raises
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(stuck)]})
    assert forget(runtime, layout, KEY, run=gateway) is False
    assert [method for method, _ in gateway.calls] == ["sessions.delete"]


def test_a_path_that_climbs_or_links_out_of_the_state_folder_is_never_unlinked(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    outside = tmp_path / "x.jsonl.deleted.1.zst"
    outside.write_bytes(b"keep")
    climbing = sessions / ".." / ".." / ".." / ".." / "x.jsonl.deleted.1.zst"
    link = sessions / "y.jsonl.deleted.1.zst"
    link.symlink_to(outside)
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(climbing), str(link)]})
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert outside.exists()


def test_an_archive_an_earlier_forget_left_is_swept_after_the_next_one(tmp_path):
    """The final review's I1: a forget cut short after the gateway's delete (a timeout, a crash) left its archive, and
    the retry's delete names none. Every forget sweeps the gateway's .deleted. archives."""
    runtime, layout, sessions = setup(tmp_path)
    left = sessions / "old.jsonl.deleted.2026-12-01T00-00-00.000Z.ab.zst"
    other = layout.host_dir / "state" / "agents" / "other" / "sessions"
    other.mkdir(parents=True)
    also = other / "old.jsonl.deleted.2.zst"
    live = sessions / "current.jsonl"
    for path in (left, also, live):
        path.write_bytes(b"x")
    gateway = Gateway({"ok": True, "key": KEY, "deleted": False, "archived": []})
    assert forget(runtime, layout, KEY, run=gateway) is True
    assert not left.exists()
    assert not also.exists()
    assert live.exists()


def test_an_archive_already_gone_is_no_failure(tmp_path):
    runtime, layout, sessions = setup(tmp_path)
    gone = sessions / "abc.jsonl.deleted.1.zst"
    gateway = Gateway({"ok": True, "key": KEY, "deleted": True, "archived": [str(gone)]})
    assert forget(runtime, layout, KEY, run=gateway) is True


# ---- people's sessions, weekly at night ---------------------------------------------------------------------------
DAY = 86_400.0
NIGHT = 1_799_983_200.0  # 2027-01-15 04:20 in the test config's Europe/Berlin
AFTERNOON = 1_800_018_000.0  # 14:00 the same day


class Forgets:
    def __init__(self, ok=True):
        self.keys, self.ok = [], ok

    async def __call__(self, key):
        self.keys.append(key)
        return self.ok


def pruner(conn, forgets, clock, *, ready=lambda: True):
    from klepa_core.events import EventLog
    from klepa_core.host.sessions import SessionPruner

    members = {"owner": (1001, "session-owner"), "member": (1002, "session-member")}
    return SessionPruner(conn, members, forgets, "Europe/Berlin", EventLog(conn), ready=ready, clock=clock)


def forgotten(conn, person):
    row = conn.execute("SELECT value FROM host_setting WHERE key = ?", (f"session_forgotten:{person}",)).fetchone()
    return None if row is None else float(row[0])


def test_a_session_never_forgotten_is_forgotten_and_the_time_kept(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(NIGHT), Forgets()
    asyncio.run(pruner(conn, forgets, clock).run("2026-12-02"))
    assert forgets.keys == ["session-owner", "session-member"]
    assert forgotten(conn, "owner") == clock()


def test_one_forgotten_six_days_ago_is_kept_and_seven_days_ago_forgotten(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(NIGHT), Forgets()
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
    clock, forgets = Clock(NIGHT), Forgets()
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
    clock = Clock(NIGHT)
    asyncio.run(pruner(conn, Forgets(ok=False), clock).run("2026-12-02"))
    assert forgotten(conn, "owner") is None
    events = [row[0] for row in conn.execute("SELECT kind FROM event_log WHERE kind = 'session_forget_failed'")]
    assert len(events) == 2  # each failure is logged


def test_a_week_that_starts_a_few_seconds_early_still_forgets(core_db):
    """The final review's I3: last week's forget was recorded a little after 04:15, this week's job starts at 04:15."""
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(NIGHT), Forgets()
    conn.execute(
        "INSERT INTO host_setting(key, value) VALUES ('session_forgotten:owner', ?)", (str(NIGHT - 7 * DAY + 20),)
    )
    asyncio.run(pruner(conn, forgets, clock).run("2027-01-15"))
    assert "session-owner" in forgets.keys


def test_a_catch_up_run_in_the_daytime_forgets_nobody(core_db):
    """The final review's I2: the Mac slept at 04:15 and the scheduler catches up at 14:00; a person mid-conversation
    must not lose the last turns. The next night forgets."""
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    forgets = Forgets()
    asyncio.run(pruner(conn, forgets, Clock(AFTERNOON)).run("2027-01-15"))
    assert forgets.keys == []
    assert forgotten(conn, "owner") is None


def test_a_gateway_that_is_not_running_is_asked_nothing(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    forgets = Forgets()
    asyncio.run(pruner(conn, forgets, Clock(NIGHT), ready=lambda: False).run("2027-01-15"))
    assert forgets.keys == []


def test_an_ended_turn_does_not_hold_a_member_back(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    clock, forgets = Clock(NIGHT), Forgets()
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, registered_at, expires_at, "
        "ended_at) VALUES ('r1', 'b', 1001, 1001, ?, ?, ?, ?)",
        (clock() - 60, clock() - 60, clock() + 600, clock() - 30),
    )
    asyncio.run(pruner(conn, forgets, clock).run("2027-01-15"))
    assert "session-owner" in forgets.keys


def test_the_nightly_forget_covers_each_members_chat(core_db, monkeypatch):
    """The daily jobs forget each member's chat on the member's own agent, with or without a reader; with no host,
    none."""
    from types import SimpleNamespace

    from klepa_core import app
    from klepa_core.app import _daily_jobs
    from klepa_core.host.agents import Agents
    from klepa_core.host.sessions import PRUNE_AT

    monkeypatch.setattr(app, "_forget_chat", lambda cfg: Forgets())
    cfg, conn, _ = core_db
    backups = SimpleNamespace(daily=None)
    agents = Agents({cfg.members[0].telegram_id: "m1"})
    host = SimpleNamespace(reader=None, adapter=SimpleNamespace(turns=SimpleNamespace(agents=agents)),
                           supervisor=SimpleNamespace(may_release=bool))  # fmt: skip
    jobs = {job.name: job for job in _daily_jobs(cfg, backups, None, host, conn)}
    assert jobs["forget_sessions"].at == PRUNE_AT
    keys = [key for _, key in jobs["forget_sessions"].run.__self__.members.values()]
    first, second = (m.telegram_id for m in cfg.members)
    assert keys == [f"agent:m1:telegram:direct:{first}", f"agent:main:telegram:direct:{second}"]
    assert "forget_sessions" not in {job.name for job in _daily_jobs(cfg, backups, None, None, conn)}


# ---- copies of the gateway's older state (#647) ----------------------------------------------------------------------
CAPTURE = "host/state.update-captures/doctor-1"
BACKUPS = (
    "host/state/agents/main/agent/openclaw-agent.sqlite.pre-startup-migration-1.bak",
    "host/state/state/openclaw.sqlite.pre-startup-migration-1.bak",
)
STAMP = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
ASIDE = f"before-upgrade-0.3.0-{STAMP}/host-state"
OTHERS = (
    "host/state/agents/main/agent/openclaw-agent.sqlite",
    "host/state/state/openclaw.sqlite",
    "host/state/state/mine.bak",
    "host/state.update-captures/.openclaw-private-update-capture",
    f"before-upgrade-0.3.0-{STAMP}/core.db",
)


def old_copies(tmp_path, *, version=rt.OPENCLAW_VERSION):
    """A state that was migrated, with OpenClaw's copies and Core's own of it, and what must stay."""
    _, layout, _ = setup(tmp_path)
    for name in (f"{CAPTURE}/payload/0", *BACKUPS, f"{ASIDE}/state/openclaw.sqlite", *OTHERS):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"conversations")
    (layout.host_dir / rt.STATE_VERSION).write_text(f"{version}\n")
    return layout, [tmp_path / name for name in (CAPTURE, *BACKUPS, ASIDE)], [tmp_path / name for name in OTHERS]


def test_copies_of_an_old_state_go_after_a_week_and_nothing_else(tmp_path):
    """#647: a conversation lives a week in the gateway (the owner, 2026-12-02), in the copies too."""
    layout, copies, others = old_copies(tmp_path)
    assert drop_old_copies(layout, tmp_path, time.time() + 6 * DAY) == (0, 0)
    assert all(path.exists() for path in copies)
    assert drop_old_copies(layout, tmp_path, time.time() + 7 * DAY) == (4, 0)
    assert not any(path.exists() for path in copies)
    assert all(path.exists() for path in others)
    assert drop_old_copies(layout, tmp_path, time.time() + 7 * DAY) == (0, 0)


def test_cores_own_copy_of_a_long_unchanged_state_stays_its_week(tmp_path, make_config):
    """Review of #650: copytree gives the copy the times of the state it copies, on macOS its birth too, so the copy
    looked weeks old on its first night. Its age is in its folder's name."""
    import os

    from klepa_core.upgrade import copy_aside

    cfg = make_config()
    layout, _, _ = old_copies(cfg.data_dir)
    state = layout.host_dir / "state"
    long_ago = time.time() - 60 * DAY
    os.utime(state, (long_ago, long_ago))
    aside = copy_aside(cfg, "0.3.72", with_host_state=True)
    assert (aside / "host-state").is_dir()
    drop_old_copies(layout, cfg.data_dir, time.time() + 6 * DAY)
    assert (aside / "host-state").is_dir()
    drop_old_copies(layout, cfg.data_dir, time.time() + 7 * DAY)
    assert not (aside / "host-state").exists()


def test_a_state_not_yet_made_ready_keeps_its_copies(tmp_path):
    """The migration did not end: the copies are the way back."""
    layout, copies, _ = old_copies(tmp_path, version="2026.1.1")
    assert drop_old_copies(layout, tmp_path, time.time() + 30 * DAY) == (0, 0)
    assert all(path.exists() for path in copies)


def test_a_copy_that_cannot_be_removed_holds_no_other(tmp_path, monkeypatch):
    layout, copies, _ = old_copies(tmp_path)

    def stuck(path):
        (path / "payload" / "0").unlink(missing_ok=True)  # part of it went
        raise PermissionError

    real = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda path: stuck(path) if path == copies[0] else real(path))
    assert drop_old_copies(layout, tmp_path, time.time() + 7 * DAY) == (3, 1)
    monkeypatch.undo()
    assert [path.exists() for path in copies] == [True, False, False, False]
    assert drop_old_copies(layout, tmp_path, time.time() + 7 * DAY) == (1, 0)


def test_a_link_among_the_copies_is_not_followed(tmp_path):
    layout, _, _ = old_copies(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    (outside / "agent").mkdir(parents=True)
    kept = [outside / "photo.jpg", outside / "agent" / "x.pre-startup-migration-2.bak"]
    for path in kept:
        path.write_bytes(b"photo")
    (layout.host_dir / "state.update-captures" / "doctor-2").symlink_to(outside)
    (layout.host_dir / "state" / "state" / "x.pre-startup-migration-2.bak").symlink_to(kept[0])
    (layout.host_dir / "state" / "agents" / "linked").symlink_to(outside)
    drop_old_copies(layout, tmp_path, time.time() + 30 * DAY)
    assert all(path.exists() for path in kept)


def test_the_nightly_forget_drops_the_old_copies_too(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    asked = []
    for hour, ready in ((AFTERNOON, True), (NIGHT, False), (NIGHT, True)):
        job = pruner(conn, Forgets(), Clock(hour), ready=lambda ready=ready: ready)
        job.copies = lambda now: asked.append(now) or (2, 1)
        asyncio.run(job.run("2026-12-02"))
    assert asked == [NIGHT]
    kinds = [row[0] for row in conn.execute("SELECT kind FROM event_log ORDER BY id")]
    assert kinds[-2:] == ["old_copies_dropped", "old_copies_failed"]


# ---- after a restore (stage 4c part 4B follow-up) -------------------------------------------------------------------
def after_restore(conn, forgets, clock, *, ready=lambda: True):
    from klepa_core.events import EventLog
    from klepa_core.host.sessions import RestoreForget

    members = {"owner": (1001, "session-owner"), "member": (1002, "session-member")}
    return RestoreForget(conn, members, forgets, EventLog(conn), ready=ready, clock=clock, retry=0.01)


def mark(conn):
    from klepa_core.host.sessions import RESTORE_MARK

    conn.execute("INSERT INTO host_setting(key, value) VALUES (?, '1')", (RESTORE_MARK,))


def test_after_a_restore_every_session_is_forgotten_once_the_gateway_runs(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    mark(conn)
    clock, forgets, ready = Clock(AFTERNOON), Forgets(), [False]
    forget = after_restore(conn, forgets, clock, ready=lambda: ready[0])
    assert forget.pending()

    async def scene():
        stop = asyncio.Event()
        task = asyncio.create_task(forget.run(stop))
        await asyncio.sleep(0.05)
        assert forgets.keys == []  # the gateway is not up yet
        ready[0] = True
        await asyncio.wait_for(task, 2)

    asyncio.run(scene())
    assert forgets.keys == ["session-owner", "session-member"]  # in the daytime too: nobody is talking yet
    assert not forget.pending()
    assert forgotten(conn, "owner") == clock()
    assert conn.execute("SELECT 1 FROM event_log WHERE kind = 'restore_sessions_forgotten'").fetchone()


def test_a_failed_forget_after_a_restore_is_tried_again(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    mark(conn)
    forgets = Forgets(ok=False)
    forget = after_restore(conn, forgets, Clock(AFTERNOON))

    async def scene():
        stop = asyncio.Event()
        task = asyncio.create_task(forget.run(stop))
        while len(forgets.keys) < 4:
            await asyncio.sleep(0.01)
        assert forget.pending()
        forgets.ok = True
        await asyncio.wait_for(task, 2)

    asyncio.run(scene())
    assert not forget.pending()
    assert conn.execute("SELECT 1 FROM event_log WHERE kind = 'session_forget_failed'").fetchone()


def test_without_a_restore_nothing_is_forgotten(core_db):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    forgets = Forgets()
    forget = after_restore(conn, forgets, Clock(AFTERNOON))
    asyncio.run(asyncio.wait_for(forget.run(asyncio.Event()), 2))
    assert forgets.keys == []


def test_the_restore_forget_covers_each_member_and_holds_the_queue(core_db, monkeypatch):
    """Core forgets the members' sessions after a restore and holds the queue meanwhile."""
    from types import SimpleNamespace

    from klepa_core import app
    from klepa_core.events import EventLog
    from klepa_core.host.agents import Agents

    monkeypatch.setattr(app, "_forget_chat", lambda cfg: Forgets())
    cfg, conn, _ = core_db
    mark(conn)
    queue = SimpleNamespace(held=lambda: False)
    host = SimpleNamespace(queue=queue, adapter=SimpleNamespace(turns=SimpleNamespace(agents=Agents())),
                           supervisor=SimpleNamespace(may_release=bool))  # fmt: skip
    forget = app._restore_forget(cfg, host, conn, EventLog(conn))
    keys = [key for _, key in forget.members.values()]
    assert keys == [f"agent:main:telegram:direct:{m.telegram_id}" for m in cfg.members]
    assert queue.held() is True


PAGE = {"limit": 100, "offset": 0}  # sessions.list is bounded (100 newest by default): Core pages through it


class Jobs(Gateway):
    """The gateway with sessions listed: Core's background jobs and others (1b-4)."""

    def __init__(self, keys, *, delete_code=0, delete=None, page=None):
        super().__init__(delete, delete_code=delete_code)
        self.keys = keys
        self.page = page  # the gateway's own bound on a list, if the test sets one

    def __call__(self, argv, *, env=None, timeout=600.0, input=None):
        if argv[argv.index("call") + 1] == "sessions.list":
            params = json.loads(argv[argv.index("--params") + 1])
            self.calls.append(("sessions.list", params))
            offset = int(params.get("offset", 0))
            size = min(int(params.get("limit", 100)), self.page or 10**9)
            rows = self.keys[offset : offset + size]
            listed = {"sessions": [{"key": k} for k in rows], "hasMore": offset + size < len(self.keys)}
            return subprocess.CompletedProcess(argv, 0, json.dumps(listed), "")
        return super().__call__(argv, env=env, timeout=timeout, input=input)


def test_delete_jobs_deletes_every_job_session_with_its_transcript_and_no_reset(tmp_path):
    from klepa_core.host.sessions import delete_jobs

    runtime, layout, sessions = setup(tmp_path)
    archive = sessions / "abc.jsonl.deleted.2026-12-15T20-47-27.424Z.fd9e.zst"
    archive.write_bytes(b"a page")
    jobs = ["agent:main:klepa-job:7", "agent:main:klepa-job:8"]
    gateway = Jobs([*jobs, KEY, "agent:main:klepa-probe:ab"], delete={"ok": True, "archived": [str(archive)]})
    assert delete_jobs(runtime, layout, run=gateway) is True
    assert gateway.calls == [
        ("sessions.list", PAGE),
        *[("sessions.delete", {"key": key, "deleteTranscript": True}) for key in jobs],
    ]  # no reset: it would make the session again (1b-4 discovery)
    assert not archive.exists()


def test_delete_jobs_with_none_listed_is_done_and_a_failed_delete_fails(tmp_path):
    from klepa_core.host.sessions import delete_jobs

    runtime, layout, _ = setup(tmp_path)
    assert delete_jobs(runtime, layout, run=Jobs([KEY])) is True
    assert delete_jobs(runtime, layout, run=Jobs(["agent:main:klepa-job:7"], delete_code=1)) is False


# ---- 1b-7a: channel mode keys a person's sessions by their chat, one more per topic ----------------------------------
def test_forget_chat_forgets_the_chats_session_and_each_of_its_topics_and_no_other_chat(tmp_path):
    from klepa_core.host.sessions import forget_chat

    runtime, layout, _ = setup(tmp_path)
    base = "agent:main:telegram:direct:22"
    mine = [base, f"{base}:thread:22:777"]
    others = ["agent:main:telegram:direct:222", "agent:main:telegram:direct:2", "agent:main:klepa-job:7"]
    gateway = Jobs([*mine, *others])
    assert forget_chat(runtime, layout, base, run=gateway) is True
    deleted = [params["key"] for method, params in gateway.calls if method == "sessions.delete"]
    reset = [params["key"] for method, params in gateway.calls if method == "sessions.reset"]
    assert deleted == mine
    assert reset == mine


def test_forget_chat_with_no_session_listed_still_resets_the_chats_own(tmp_path):
    from klepa_core.host.sessions import forget_chat

    runtime, layout, _ = setup(tmp_path)
    gateway = Jobs(["agent:main:telegram:direct:9"])
    assert forget_chat(runtime, layout, "agent:main:telegram:direct:22", run=gateway) is True
    assert ("sessions.reset", {"key": "agent:main:telegram:direct:22", "reason": "reset"}) in gateway.calls


def test_forget_chat_fails_when_one_forget_fails(tmp_path):
    from klepa_core.host.sessions import forget_chat

    runtime, layout, _ = setup(tmp_path)
    gateway = Jobs(["agent:main:telegram:direct:22"], delete_code=1)
    assert forget_chat(runtime, layout, "agent:main:telegram:direct:22", run=gateway) is False


def test_the_nightly_and_restore_forgets_take_each_members_own_chat(core_db, monkeypatch):
    """Channel mode (1b-7a, F5): OpenClaw keys a person's session by their chat id, not v2's stand-in; Core forgets
    that chat's sessions, its topics' too, and holds people's turns while a restore's forget waits."""
    import dataclasses
    from types import SimpleNamespace

    from helpers import host_peers
    from klepa_core import app
    from klepa_core.events import EventLog
    from klepa_core.host.agents import Agents

    chats = []

    async def forgets(key):
        chats.append(key)
        return True

    monkeypatch.setattr(app, "_forget_chat", lambda cfg: forgets)
    cfg, conn, _ = core_db
    mark(conn)
    peers = host_peers()
    queue = SimpleNamespace(peers=peers, held=lambda: False)
    first, *rest = cfg.members
    agents = Agents({first.telegram_id: "m1"})  # #494: a member with an agent of their own, the rest still on main
    turns = SimpleNamespace(agents=agents)
    host = SimpleNamespace(
        queue=queue, supervisor=SimpleNamespace(may_release=bool), adapter=SimpleNamespace(turns=turns)
    )
    channel = dataclasses.replace(cfg, host=SimpleNamespace(gateway="launchd", mode="channel"))
    forget = app._restore_forget(channel, host, conn, EventLog(conn))
    expected = [f"agent:m1:telegram:direct:{first.telegram_id}"]
    expected += [f"agent:main:telegram:direct:{m.telegram_id}" for m in rest]
    assert [key for _, key in forget.members.values()] == expected
    assert forget.forget is forgets
    jobs = {job.name: job for job in app._daily_jobs(channel, SimpleNamespace(daily=None), None, host, conn)}
    pruner = jobs["forget_sessions"].run.__self__
    assert [key for _, key in pruner.members.values()] == expected
    assert pruner.forget is forgets


# ---- #494: after the upgrade into members' agents, people's sessions left on main go once ----------------------------
def test_person_sessions_on_main_are_pruned(tmp_path):
    from klepa_core.host.sessions import prune_person_sessions

    runtime, layout, _ = setup(tmp_path)
    people = ["agent:main:telegram:direct:111", "agent:main:telegram:direct:111:thread:111:7"]
    others = ["agent:main:klepa-job:5", "agent:m1:telegram:direct:111", "agent:m1:klepa-say:9"]
    gateway = Jobs([*people, *others], delete={"ok": True, "archived": []})
    assert prune_person_sessions(runtime, layout, run=gateway) is True
    assert gateway.calls == [
        ("sessions.list", PAGE),
        *[("sessions.delete", {"key": key, "deleteTranscript": True}) for key in people],
    ]


async def test_mains_person_sessions_are_pruned_once_the_gateway_runs(core_db):
    import asyncio

    from klepa_core.events import EventLog
    from klepa_core.host.sessions import MainPrune

    _, conn, _ = core_db
    calls, ready = [], [False]

    async def prune() -> bool:
        calls.append(1)
        return len(calls) > 1  # the first try fails: tried again

    events = EventLog(conn)
    job = MainPrune(conn, prune, events, ready=lambda: ready[0], retry=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(job.run(stop))
    await asyncio.sleep(0.05)
    assert calls == []  # not before the gateway runs
    ready[0] = True
    await asyncio.wait_for(task, 2)
    assert len(calls) == 2
    assert "main_sessions_pruned" in events.kinds()
    await MainPrune(conn, prune, events).run(stop)  # done once: never again
    assert len(calls) == 2


def test_core_prunes_mains_person_sessions_only_once_members_have_agents(core_db):
    import dataclasses
    from types import SimpleNamespace

    from klepa_core import app
    from klepa_core.events import EventLog
    from klepa_core.host.agents import Agents

    cfg, conn, _ = core_db
    channel = dataclasses.replace(cfg, host=SimpleNamespace(runtime_dir="/r"))

    def host(agents):
        turns = SimpleNamespace(agents=agents)
        return SimpleNamespace(supervisor=SimpleNamespace(may_release=bool), adapter=SimpleNamespace(turns=turns))

    assert app._main_prune(channel, host(Agents()), conn, EventLog(conn)) is None  # nobody has an agent yet
    job = app._main_prune(channel, host(Agents({cfg.members[0].telegram_id: "m1"})), conn, EventLog(conn))
    assert job is not None
    assert not job.done()


def test_a_list_past_one_page_is_read_to_its_end(tmp_path):
    """Review of #513: sessions.list gives the newest 100 by default; Core pages, so no session is left behind."""
    from klepa_core.host.sessions import prune_person_sessions

    runtime, layout, _ = setup(tmp_path)
    people = [f"agent:main:telegram:direct:{n}" for n in range(150)]
    gateway = Jobs(people, delete={"ok": True, "archived": []}, page=100)
    assert prune_person_sessions(runtime, layout, run=gateway) is True
    lists = [params for call, params in gateway.calls if call == "sessions.list"]
    assert lists == [{"limit": 100, "offset": 0}, {"limit": 100, "offset": 100}]
    assert len([call for call, _ in gateway.calls if call == "sessions.delete"]) == 150


def test_reminder_words_left_on_main_go_with_the_prune(tmp_path):
    """Review of #513: a reminder's words that ended just before the upgrade ran on main; their session goes too."""
    from klepa_core.host.sessions import prune_person_sessions

    runtime, layout, _ = setup(tmp_path)
    gateway = Jobs(["agent:main:klepa-say:9", "agent:m1:klepa-say:10"], delete={"ok": True, "archived": []})
    assert prune_person_sessions(runtime, layout, run=gateway) is True
    deleted = [params["key"] for call, params in gateway.calls if call == "sessions.delete"]
    assert deleted == ["agent:main:klepa-say:9"]
