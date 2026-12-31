"""#93, #766: Core begins people's conversations in the gateway anew itself: a session that is there is reset, one that
is not is left alone, and only one a gateway call created may be deleted."""

import threading
import time

import pytest

from klepa_core.host import sessions as module
from klepa_core.host.gatewaycall import GatewayCallError
from klepa_core.host.reference import HostLayout
from klepa_core.host.sessions import begin_anew, delete_one, gateway_made, gateway_made_keys, reset

KEY = "agent:main:telegram:direct:42"
TOPIC = f"{KEY}:thread:42:777"
# as sessions.list gives them (OpenClaw 2026.12.20)
A_PERSONS = {"createdVia": "channel", "createdActor": {"type": "human", "id": "42", "identity": {"type": "legacy"}}}
THE_GATEWAYS = {
    "createdVia": "operator",
    "createdActor": {"type": "human", "id": "gateway-owner", "identity": {"type": "profile", "id": "gateway-owner"}},
}


class Gateway:
    """The gateway's session methods as Core calls them: lists its sessions, records each call, answers by a script."""

    def __init__(self, rows=(), *, delete=None, refuses=None, page=None):
        self.calls = []
        self.timeouts = []
        self.rows = [{"sessionId": f"id-{n}"} | row for n, row in enumerate(rows)]
        self.delete = {"ok": True, "deleted": True, "archived": []} if delete is None else delete
        self.refuses = refuses  # the method it refuses
        self.page = page  # the gateway's own bound on a list, if the test sets one

    def __call__(self, method, params, seconds):
        self.calls.append((method, params))
        self.timeouts.append(seconds)
        if method == self.refuses:
            raise GatewayCallError(method, "INVALID_REQUEST", f"{KEY} changed before reset", sent=True)
        if method == "sessions.delete":
            return self.delete
        if method == "sessions.reset":
            return {"ok": True}
        assert method == "sessions.list"
        offset = int(params.get("offset", 0))
        size = min(int(params.get("limit", 100)), self.page or 10**9)
        return {"sessions": self.rows[offset : offset + size], "hasMore": offset + size < len(self.rows)}

    @property
    def changes(self):
        return [(method.split(".")[1], params["key"]) for method, params in self.calls if method != "sessions.list"]


def setup(tmp_path):
    layout = HostLayout(runtime_dir=tmp_path / "runtime", host_dir=tmp_path / "host")
    sessions = layout.host_dir / "state" / "agents" / "main" / "sessions"
    sessions.mkdir(parents=True)
    return layout, sessions


def test_a_persons_conversation_begins_anew_by_a_reset_of_the_very_session_that_is_there(tmp_path):
    """#766: deleted and reset, it would be created anew in the gateway owner's name."""
    layout, _ = setup(tmp_path)
    others = [f"{KEY}2", "agent:main:telegram:direct:4", "agent:main:klepa-job:7"]
    gateway = Gateway([{"key": KEY} | A_PERSONS, {"key": TOPIC} | A_PERSONS, *({"key": key} for key in others)])
    assert begin_anew(gateway, layout, KEY).how == "reset"
    assert gateway.calls[1:] == [
        ("sessions.reset", {"key": KEY, "reason": "reset", "expectedSessionId": "id-0"}),
        ("sessions.reset", {"key": TOPIC, "reason": "reset", "expectedSessionId": "id-1"}),
    ]


def test_where_there_is_no_session_none_is_made(tmp_path):
    layout, _ = setup(tmp_path)
    gateway = Gateway([{"key": "agent:main:telegram:direct:9"} | A_PERSONS])
    assert begin_anew(gateway, layout, KEY, remake={KEY}).how == "missing"
    assert reset(gateway, layout, KEY) is False  # nothing was reset
    assert gateway.changes == []


def test_a_session_a_gateway_call_created_is_deleted_only_where_the_caller_says_so(tmp_path):
    layout, sessions = setup(tmp_path)
    archive = sessions / "abc.jsonl.deleted.2026-12-02T07-43-46.788Z.fd84.zst"
    archive.write_bytes(b"pictures")
    rows = [{"key": KEY} | THE_GATEWAYS, {"key": TOPIC} | A_PERSONS]
    gateway = Gateway(rows)
    assert begin_anew(gateway, layout, KEY).how == "reset"
    assert gateway.changes == [("reset", KEY), ("reset", TOPIC)]
    gateway = Gateway(rows, delete={"ok": True, "deleted": True, "archived": [str(archive)]})
    assert begin_anew(gateway, layout, KEY, remake={KEY}).how == "deleted"
    assert gateway.changes == [("delete", KEY), ("reset", TOPIC)]  # and no reset after the delete: it would create it
    assert gateway.calls[1][1] == {"key": KEY, "deleteTranscript": True, "expectedSessionId": "id-0"}
    assert not archive.exists()


def test_one_session_alone(tmp_path):
    """The ledger's: a turn died with the gateway; and "forget this" (#627), which never deletes."""
    layout, _ = setup(tmp_path)
    gateway = Gateway([{"key": KEY} | THE_GATEWAYS, {"key": TOPIC} | A_PERSONS])
    assert begin_anew(gateway, layout, KEY, topics=False).how == "reset"
    assert reset(gateway, layout, KEY) is True
    assert gateway.changes == [("reset", KEY)] * 2


@pytest.mark.parametrize("fails", ["sessions.list", "sessions.reset", "sessions.delete", None])
def test_what_fails_is_a_failure(tmp_path, fails):
    layout, _ = setup(tmp_path)
    row = {"key": KEY} | (A_PERSONS if fails == "sessions.reset" else THE_GATEWAYS)
    gateway = Gateway([row], refuses=fails, delete={"ok": False})  # None: an answer that says no
    assert begin_anew(gateway, layout, KEY, remake={KEY}).how == "failed"
    if fails in ("sessions.list", "sessions.reset"):
        assert reset(gateway, layout, KEY) is False


def test_the_look_and_the_reset_share_one_limit(tmp_path, monkeypatch):
    """A caller that holds a chat's messages meanwhile counts on it (#627)."""
    layout, _ = setup(tmp_path)
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    gateway = Gateway([{"key": KEY} | A_PERSONS])

    def slow(*args):
        now[0] += 20.0
        return gateway(*args)

    assert reset(slow, layout, KEY) is True
    assert gateway.timeouts == [30.0, 10.0]
    now[0], gateway.calls = 100.0, []

    def slower(*args):
        now[0] += 31.0
        return gateway(*args)

    assert reset(slower, layout, KEY) is False
    assert gateway.changes == []


def test_a_chat_of_many_topics_on_a_slow_gateway_begins_anew_all_the_same(tmp_path, monkeypatch):
    """The review of #766: with one limit for all of it a restore would try again for ever, and hold everybody's
    messages meanwhile."""
    layout, _ = setup(tmp_path)
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    gateway = Gateway([{"key": KEY} | A_PERSONS, *({"key": f"{KEY}:thread:42:{n}"} | A_PERSONS for n in range(25))])

    def slow(*args):
        now[0] += 5.0
        return gateway(*args)

    assert begin_anew(slow, layout, KEY).how == "reset"
    assert len(gateway.changes) == 26


def test_only_the_sessions_a_gateway_call_created_when_the_others_are_not_due(tmp_path):
    layout, _ = setup(tmp_path)
    rows = [{"key": KEY} | A_PERSONS, {"key": TOPIC} | THE_GATEWAYS]
    gateway = Gateway(rows)
    assert begin_anew(gateway, layout, KEY, remake={TOPIC}, others=False).how == "deleted"
    assert gateway.changes == [("delete", TOPIC)]


def test_only_a_session_that_was_written_down_is_deleted_and_what_was_reset_is_told(tmp_path):
    """#627: one the gateway made after the list was read is not in Core's record of what it deletes."""
    layout, _ = setup(tmp_path)
    rows = [{"key": KEY} | THE_GATEWAYS, {"key": TOPIC} | THE_GATEWAYS]
    gateway = Gateway(rows)
    assert begin_anew(gateway, layout, KEY, remake={TOPIC}) == ("deleted", (KEY,))
    assert gateway.changes == [("reset", KEY), ("delete", TOPIC)]
    gateway = Gateway(rows)
    assert begin_anew(gateway, layout, KEY, remake={TOPIC}, others=False) == ("deleted", ())
    assert gateway.changes == [("delete", TOPIC)]
    assert begin_anew(Gateway(rows), layout, KEY) == ("reset", (KEY, TOPIC))


def test_a_list_that_is_none_is_no_empty_one_and_the_log_names_no_chat(tmp_path, caplog):
    layout, _ = setup(tmp_path)
    assert begin_anew(lambda *args: {"ok": True}, layout, KEY).how == "failed"
    refuses = Gateway([{"key": KEY} | A_PERSONS], refuses="sessions.reset")
    assert begin_anew(refuses, layout, KEY).how == "failed"
    assert reset(refuses, layout, KEY) is False
    assert "INVALID_REQUEST" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    ("row", "made"),
    [
        (A_PERSONS, False),
        (THE_GATEWAYS, True),
        (THE_GATEWAYS | {"createdVia": "run"}, True),  # Core's own turn came first
        (A_PERSONS | {"owner": {"actor": {"type": "human", "id": "somebody"}}}, True),
        (A_PERSONS | {"owner": {"actor": {"type": "agent", "id": "m1"}}}, False),
        ({}, False),  # an older session, of nobody: OpenClaw keeps its tools' names
        ({"createdActor": "?", "owner": 7}, False),
    ],
)
def test_whose_a_session_is(row, made):
    assert gateway_made(row) is made


def test_the_sessions_a_gateway_call_created_are_known_or_none():
    rows = [{"key": KEY} | THE_GATEWAYS, {"key": TOPIC} | A_PERSONS]
    assert gateway_made_keys(Gateway(rows)) == {KEY}
    assert gateway_made_keys(Gateway(rows, refuses="sessions.list")) == set()


# ---- a delete's archive: a finished job's or reminder's session, or one made anew -----------------------------------
def deleted(tmp_path, archived):
    layout, sessions = setup(tmp_path)
    gateway = Gateway(delete={"ok": True, "deleted": True, "archived": [str(path) for path in archived(sessions)]})
    return module.delete_one(gateway, layout, KEY), layout, sessions


@pytest.mark.parametrize(("refusals", "done"), [(2, True), (4, True), (5, False)])
def test_a_delete_the_gateway_cannot_do_yet_is_asked_again_within_seconds(tmp_path, monkeypatch, refusals, done):
    """#803: asked right after a turn's end, it was refused, and Core tried again only after a minute."""
    layout, _ = setup(tmp_path)
    waited = []
    now = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: (waited.append(seconds), now.append(now.pop() + seconds)))
    gateway = Gateway([{"key": "agent:main:klepa-job:7"}])
    left = [refusals]

    def busy(method, params, seconds):
        if method == "sessions.delete" and left[0]:
            left[0] -= 1
            raise GatewayCallError(
                method, "UNAVAILABLE", f"Session {KEY} is still active; try again in a moment.", sent=True
            )
        return gateway(method, params, seconds)

    assert module.delete_jobs(busy, layout) is done
    assert waited == [0.5, 1.0, 2.0, 4.0][:refusals]


def test_a_delete_that_fails_slowly_is_not_asked_for_ever(tmp_path, monkeypatch):
    """Core's stop waits for it, and launchd ends Core after 20 s."""
    layout, _ = setup(tmp_path)
    now, asked = [0.0], []
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: now.append(now.pop() + seconds))

    def slow(method, params, seconds):
        asked.append(params)
        now.append(now.pop() + 6.0)
        raise GatewayCallError(method, "UNAVAILABLE", "could not be stopped safely", sent=True)

    assert module.delete_one(slow, layout, KEY, again=module.DELETE_AGAIN_SECONDS) is False
    assert len(asked) == 2


def test_a_persons_session_is_never_deleted_a_second_time_at_once(tmp_path, monkeypatch):
    """A message may have come meanwhile, and a delete ends its turn."""
    monkeypatch.setattr(module.time, "sleep", lambda seconds: pytest.fail("asked again"))
    layout, _ = setup(tmp_path)

    def busy(method, params, seconds):
        if method == "sessions.list":
            return {"sessions": [{"key": KEY, "sessionId": "s"} | THE_GATEWAYS]}
        raise GatewayCallError(method, "UNAVAILABLE", "still active; try again in a moment", sent=True)

    assert begin_anew(busy, layout, KEY, remake={KEY}).how == "failed"


def test_a_delete_refused_for_good_is_asked_once(tmp_path, monkeypatch):
    monkeypatch.setattr(module.time, "sleep", lambda seconds: pytest.fail("asked again"))
    layout, _ = setup(tmp_path)
    gateway = Gateway(refuses="sessions.delete")
    assert module.delete_one(gateway, layout, KEY) is False
    assert len(gateway.calls) == 1

    def busy(method, params, seconds):
        raise GatewayCallError(method, "UNAVAILABLE", "still active; try again in a moment", sent=True)

    assert module.delete_one(busy, layout, KEY) is False  # a reminder's: its loop has others to serve


def test_a_delete_never_unlinks_a_path_outside_the_state_folder_or_not_deleted(tmp_path):
    outside = tmp_path / "x.jsonl.deleted.1.zst"
    outside.write_bytes(b"keep")

    def archived(sessions):
        (sessions / "abc.jsonl").write_bytes(b"keep")
        (sessions / "y.jsonl.deleted.1.zst").symlink_to(outside)
        climbing = sessions / ".." / ".." / ".." / ".." / "x.jsonl.deleted.1.zst"
        return [outside, sessions / "abc.jsonl", climbing, sessions / "y.jsonl.deleted.1.zst"]

    done, _, sessions = deleted(tmp_path, archived)
    assert done is True
    assert outside.exists()
    assert (sessions / "abc.jsonl").exists()


def test_an_archive_that_cannot_be_removed_fails_and_one_already_gone_does_not(tmp_path):
    def stuck(sessions):
        (sessions / "abc.jsonl.deleted.1.zst").mkdir()  # unlink raises
        return [sessions / "abc.jsonl.deleted.1.zst"]

    assert deleted(tmp_path / "stuck", stuck)[0] is False
    assert deleted(tmp_path / "gone", lambda sessions: [sessions / "gone.jsonl.deleted.1.zst"])[0] is True


def test_an_archive_an_earlier_delete_left_is_swept_after_the_next_one(tmp_path):
    """The final review's I1: one cut short after the gateway's delete (a timeout, a crash) left its archive, and the
    retry's delete names none. Every delete sweeps the gateway's .deleted. archives."""

    def archived(sessions):
        other = sessions.parent.parent / "other" / "sessions"
        other.mkdir(parents=True)
        for path in (sessions / "old.jsonl.deleted.1.zst", other / "old.jsonl.deleted.2.zst", sessions / "now.jsonl"):
            path.write_bytes(b"x")
        return []

    done, layout, _ = deleted(tmp_path, archived)
    assert done is True
    assert [path.name for path in (layout.host_dir / "state").rglob("*.*")] == ["now.jsonl"]


def test_a_sweep_waits_for_another_threads_delete(tmp_path):
    """#555: the gateway renames the transcript to its archive and then opens it; another thread's sweep took it."""
    layout, folder = setup(tmp_path)
    archive = folder / "a.jsonl.deleted.1"
    renamed, found = threading.Event(), []

    def slow(method, params, seconds):
        archive.write_text("x")
        renamed.set()
        time.sleep(0.2)
        found.append(archive.exists())
        return {"ok": True}

    other = threading.Thread(target=delete_one, args=(slow, layout, "agent:main:klepa-job:7"))
    other.start()
    assert renamed.wait(5)
    assert delete_one(Gateway(), layout, "agent:main:klepa-job:8") is True  # its own sweep, meanwhile
    other.join()
    assert found == [True]
    assert not archive.exists()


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


@pytest.mark.parametrize(
    "waits",
    ["nothing", "a message", "one of last week", "one joined to a file", "a file", "a file whose program is missing"],
)
def test_a_conversation_a_gateway_call_created_is_made_anew_at_the_next_night_unless_something_waits(core_db, waits):
    """#766: a message Core starts itself in the empty place would create it as the gateway's once more. What will
    never be answered any more does not hold it back for ever."""
    import asyncio

    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.host.sessions import SessionPruner

    _, conn, _ = core_db
    clock, forgets, remakes = Clock(NIGHT), Forgets(), []
    ages = {"owner": 1, "member": 7, "third": 1}  # the member's week is over
    conn.executemany(
        "INSERT INTO host_setting(key, value) VALUES (?, ?)",
        [(f"session_forgotten:{who}", str(clock() - days * DAY)) for who, days in ages.items()],
    )
    message = (
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at, joined_to) "
        "VALUES ('text', 1001, ?, 1001, 0, ?, ?)"
    )
    if waits in ("a message", "one of last week"):
        conn.execute(message, (5, clock() - (60 if waits == "a message" else 7 * DAY), None))
    elif waits == "one joined to a file":
        batch = conn.execute(message, (4, clock() - 60, None)).lastrowid
        conn.execute("UPDATE host_message SET missed_at = 1 WHERE id = ?", (batch,))  # told lost: the batch alone
        conn.execute(message, (5, clock() - 60, batch))
    elif waits.startswith("a file"):
        kind, state = ("pdf", "running") if waits == "a file" else ("voice", "queued")
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("INSERT INTO job(evidence_id, kind, state, created_at) VALUES ('ev1', ?, ?, 0)", (kind, state))

    async def made():
        return {"session-owner", "session-member:thread:1002:7"}

    async def remake(key, made, others, still):
        assert still()
        remakes.append((key, set(made), others))
        return True

    members = {"owner": (1001, "session-owner"), "member": (1002, "session-member"), "third": (1003, "session-third")}
    pruner = SessionPruner(
        conn, members, forgets, "Europe/Berlin", EventLog(conn), clock=clock, made=made, remake=remake,
        readable=lambda: {"pdf"},
    )  # fmt: skip
    asyncio.run(pruner.run("2026-12-02"))
    owners = ("session-owner", {"session-owner"}, False)
    members_ = ("session-member", {"session-member:thread:1002:7"}, True)
    held = [row[0] for row in conn.execute("SELECT kind FROM event_log WHERE kind = 'session_remake_waits'")]
    if waits == "a message":
        assert (remakes, forgets.keys, len(held)) == ([members_], [], 1)
    elif waits == "a file":  # whose it is does not matter; the week's forget comes all the same
        assert (remakes, forgets.keys, len(held)) == ([], ["session-member"], 1)
    else:
        assert (remakes, forgets.keys, held) == ([owners, members_], [], [])
    assert forgotten(conn, "owner") == clock() - DAY  # the others of the chat keep their week
    assert forgotten(conn, "member") == clock()
    assert forgotten(conn, "third") == clock() - DAY


@pytest.mark.parametrize("came", ["nothing", "a message", "one that has its answer", "another's"])
def test_a_conversation_used_since_the_job_began_waits_for_the_next_night(core_db, came):
    """#778: the delete waits for the lock all resets share, and somebody may write and get the answer meanwhile."""
    import asyncio

    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.host.sessions import SessionPruner

    _, conn, _ = core_db
    clock, forgets, said = Clock(NIGHT), Forgets(), []

    async def made():
        return {"session-member"}

    async def remake(key, made, others, still):
        clock.advance(20)
        if came != "nothing":
            chat = 1001 if came == "another's" else 1002
            answered = clock() + 5 if came == "one that has its answer" else None
            conn.execute(
                "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at, answered_at) "
                "VALUES ('text', ?, 5, ?, 0, ?, ?)",
                (chat, chat, clock(), answered),
            )
        clock.advance(10)
        said.append(still())
        return True if said[-1] else None

    pruner = SessionPruner(
        conn, {"member": (1002, "session-member")}, forgets, "Europe/Berlin", EventLog(conn), clock=clock, made=made,
        remake=remake,
    )  # fmt: skip
    asyncio.run(pruner.run("2026-12-02"))
    kinds = [row[0] for row in conn.execute("SELECT kind FROM event_log WHERE kind LIKE 'session_%'")]
    if came in ("nothing", "another's"):
        assert (said, kinds, forgotten(conn, "member")) == ([True], [], clock())
    else:  # its week too: the next night looks again
        assert (said, kinds, forgotten(conn, "member")) == ([False], ["session_remake_waits"], None)
    assert forgets.keys == []


def test_nothing_is_deleted_of_a_member_who_had_something_forgotten(core_db):
    """#627: the reset after a forget would go with the session. It is reset with the week, as every other."""
    import asyncio

    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.host.sessions import SessionPruner

    _, conn, _ = core_db
    clock, forgets, remakes = Clock(NIGHT), Forgets(), []
    conn.execute("INSERT INTO host_setting(key, value) VALUES ('session_forgotten:owner', ?)", (str(clock() - DAY),))

    async def made():
        return {"session-owner", "session-member"}

    async def remake(key, made, others):
        remakes.append(key)
        return True

    members = {"owner": (1001, "session-owner"), "member": (1002, "session-member")}
    pruner = SessionPruner(conn, members, forgets, "Europe/Berlin", EventLog(conn), clock=clock, made=made,
                           remake=remake, keeps=lambda person: True)  # fmt: skip
    asyncio.run(pruner.run("2026-12-02"))
    assert (remakes, forgets.keys) == ([], ["session-member"])  # whose week is over
    assert conn.execute("SELECT 1 FROM event_log WHERE kind = 'session_remake_waits'").fetchone() is None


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

    monkeypatch.setattr(app, "_gateway_made", lambda cfg: Forgets())
    monkeypatch.setattr(app, "_remake_chat", lambda cfg: Forgets())
    monkeypatch.setattr(app, "_forget_chat", lambda cfg: Forgets())
    cfg, conn, _ = core_db
    backups = SimpleNamespace(daily=None)
    agents = Agents({cfg.members[0].telegram_id: "m1"})
    host = SimpleNamespace(reader=None, queue=SimpleNamespace(readable=frozenset),
                           adapter=SimpleNamespace(turns=SimpleNamespace(agents=agents)),
                           supervisor=SimpleNamespace(may_release=bool))  # fmt: skip
    reset = SimpleNamespace(put_away=bool, remade=bool, forgetting=SimpleNamespace(keeps=bool))
    jobs = {job.name: job for job in _daily_jobs(cfg, backups, None, host, conn, forget_reset=reset)}
    assert jobs["forget_sessions"].at == PRUNE_AT
    keys = [key for _, key in jobs["forget_sessions"].run.__self__.members.values()]
    first, second = (m.telegram_id for m in cfg.members)
    assert keys == [f"agent:m1:telegram:direct:{first}", f"agent:main:telegram:direct:{second}"]
    assert "forget_sessions" not in {job.name for job in _daily_jobs(cfg, backups, None, None, conn)}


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


def test_the_channel_waits_for_two_tries_after_a_restore_and_no_longer(core_db):
    """#1264: tries that fail must not keep everybody away from Klepa. What began anew is not begun again: its chat may
    be written in by then. A try that breaks is a failed one, and the next person's comes all the same."""
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    forget = after_restore(conn, Forgets(), Clock(AFTERNOON))
    assert not forget.before_channel()  # no restore, nothing to wait for
    mark(conn)
    asked, answers = [], [RuntimeError, True, False, False, True]
    opened_after = []

    async def begin(key):
        asked.append((key, forget.before_channel()))
        answer = answers.pop(0)
        if answer is RuntimeError:
            raise RuntimeError
        return answer

    async def scene():
        task = asyncio.create_task(forget.run(asyncio.Event()))
        while forget.before_channel():
            await asyncio.sleep(0)
        opened_after.append(len(asked))
        await asyncio.wait_for(task, 2)

    forget.forget = begin
    asyncio.run(scene())
    owner, member = "session-owner", "session-member"
    assert asked == [(owner, True), (member, True), (owner, True), (owner, False), (owner, False)]
    assert opened_after == [3]  # some time before the next try
    assert not forget.pending()


def test_a_gateway_that_was_away_after_a_restore_gets_its_tries_behind_a_closed_channel_again(core_db):
    """#1264: else the channel and the next try came together, with all that people had written meanwhile."""
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    mark(conn)
    forgets, there = Forgets(ok=False), [True]
    forget = after_restore(conn, forgets, Clock(AFTERNOON), ready=lambda: there[0])

    async def scene():
        stop = asyncio.Event()
        task = asyncio.create_task(forget.run(stop))
        while forget.before_channel():
            await asyncio.sleep(0)
        there[0] = False
        while not forget.before_channel():
            await asyncio.sleep(0)
        tried = len(forgets.keys)
        there[0] = True
        while forget.before_channel():
            await asyncio.sleep(0)
        assert len(forgets.keys) - tried == 4  # two tries for each of the two
        stop.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(scene())
    assert forget.pending()


def test_a_loop_that_breaks_after_a_restore_still_lets_the_channel_open(core_db, monkeypatch):
    import asyncio

    from helpers import Clock

    _, conn, _ = core_db
    mark(conn)
    forget = after_restore(conn, Forgets(ok=False), Clock(AFTERNOON))

    def broken(*args):
        raise RuntimeError

    monkeypatch.setattr(forget.events, "log", broken)
    closed = []
    for _ in range(3):  # Core starts a loop that broke again
        with pytest.raises(RuntimeError):
            asyncio.run(forget.run(asyncio.Event()))
        closed.append(forget.before_channel())
    assert closed == [True, True, False]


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
    queue = SimpleNamespace(held=lambda chat: False)
    tools = SimpleNamespace(forgetting=SimpleNamespace(held=lambda: False))
    waiting, refused = [], []
    adapter = SimpleNamespace(
        turns=SimpleNamespace(agents=Agents()), repairs=SimpleNamespace(repairing=refused.__contains__)
    )
    host = SimpleNamespace(queue=queue, adapter=adapter, tools=tools,
                           supervisor=SimpleNamespace(may_release=lambda: True))  # fmt: skip
    reset = SimpleNamespace(put_away=lambda forget: forget, holds=waiting.__contains__)
    forget = app._restore_forget(cfg, host, conn, EventLog(conn), reset)
    keys = [key for _, key in forget.members.values()]
    assert keys == [f"agent:main:telegram:direct:{m.telegram_id}" for m in cfg.members]
    assert (queue.held(None), queue.held(1001)) == (True, True)
    assert host.supervisor.channel_waits() is True  # #1264
    assert reset.ready() is False  # the talks begin anew with the restore's own forget
    assert tools.forgetting.held() is True  # #627: the notes are looked through after it
    conn.execute("DELETE FROM host_setting")
    waiting.append(1001)  # #627: one chat's talk begins anew
    assert (queue.held(None), queue.held(1001), queue.held(1002)) == (False, True, False)
    refused.append(1002)  # #815: the provider refused another's
    assert (queue.held(None), queue.held(1001), queue.held(1002)) == (False, True, True)
    assert reset.ready() is True
    assert host.supervisor.channel_waits() is False
    assert tools.forgetting.held() is False


PAGE = {"limit": 100, "offset": 0}  # sessions.list is bounded (100 newest by default): Core pages through it


class Jobs(Gateway):
    """The gateway with sessions listed by their keys alone: Core's background jobs and others (1b-4)."""

    def __init__(self, keys, **kw):
        super().__init__([{"key": key} for key in keys], **kw)


def test_delete_jobs_deletes_every_job_session_with_its_transcript_and_no_reset(tmp_path):
    from klepa_core.host.sessions import delete_jobs

    layout, sessions = setup(tmp_path)
    archive = sessions / "abc.jsonl.deleted.2026-12-15T20-47-27.424Z.fd9e.zst"
    archive.write_bytes(b"a page")
    jobs = ["agent:main:klepa-job:7", "agent:main:klepa-job:8"]
    gateway = Jobs([*jobs, KEY, "agent:main:klepa-probe:ab"], delete={"ok": True, "archived": [str(archive)]})
    assert delete_jobs(gateway, layout) is True
    assert gateway.calls == [
        ("sessions.list", PAGE),
        *[("sessions.delete", {"key": key, "deleteTranscript": True}) for key in jobs],
    ]  # no reset: it would make the session again (1b-4 discovery)
    assert not archive.exists()


def test_delete_jobs_with_none_listed_is_done_and_a_failed_delete_fails(tmp_path):
    from klepa_core.host.sessions import delete_jobs

    layout, _ = setup(tmp_path)
    assert delete_jobs(Jobs([KEY]), layout) is True
    assert delete_jobs(Jobs(["agent:main:klepa-job:7"], refuses="sessions.delete"), layout) is False


# ---- 1b-7a: channel mode keys a person's sessions by their chat, one more per topic ----------------------------------
def test_the_nightly_and_restore_forgets_take_each_members_own_chat(core_db, monkeypatch):
    """Channel mode (1b-7a, F5): OpenClaw keys a person's session by their chat id, not v2's stand-in; Core forgets
    that chat's sessions, its topics' too, and holds people's turns while a restore's forget waits."""
    import dataclasses
    from types import SimpleNamespace

    from helpers import host_peers
    from klepa_core import app
    from klepa_core.events import EventLog
    from klepa_core.host.agents import Agents

    forgets, remakes = Forgets(), Forgets()

    monkeypatch.setattr(app, "_gateway_made", lambda cfg: Forgets())
    monkeypatch.setattr(app, "_forget_chat", lambda cfg: forgets)
    monkeypatch.setattr(app, "_remake_chat", lambda cfg: remakes)
    cfg, conn, _ = core_db
    mark(conn)
    peers = host_peers()
    queue = SimpleNamespace(peers=peers, held=lambda chat: False, readable=frozenset)
    first, *rest = cfg.members
    agents = Agents(
        {first.telegram_id: "m1"}, by_person={first.person_id: "m1"}
    )  # #494: a member with an agent of their own, the rest still on main
    turns = SimpleNamespace(agents=agents)
    host = SimpleNamespace(
        queue=queue,
        supervisor=SimpleNamespace(may_release=bool),
        adapter=SimpleNamespace(turns=turns, repairs=SimpleNamespace(repairing=lambda chat: False)),
        tools=SimpleNamespace(forgetting=SimpleNamespace()),
    )
    channel = dataclasses.replace(cfg, host=SimpleNamespace(gateway="launchd", mode="channel"))
    wrapped = []

    def put_away(forget):  # never beside another reset, and it counts as one (#627)
        wrapped.append(forget)
        return forget

    kept = []
    reset = SimpleNamespace(
        put_away=put_away, remade=put_away, holds=lambda chat: False, forgetting=SimpleNamespace(keeps=kept.append)
    )
    forget = app._restore_forget(channel, host, conn, EventLog(conn), reset)
    expected = [f"agent:m1:telegram:direct:{first.telegram_id}"]
    expected += [f"agent:main:telegram:direct:{m.telegram_id}" for m in rest]
    assert [key for _, key in forget.members.values()] == expected
    assert forget.forget is forgets  # never the one that may delete: the person must not see the turns after
    daily = app._daily_jobs(channel, SimpleNamespace(daily=None), None, host, conn, forget_reset=reset)
    jobs = {job.name: job for job in daily}
    pruner = jobs["forget_sessions"].run.__self__
    assert [key for _, key in pruner.members.values()] == expected
    assert (pruner.forget, pruner.remake) == (forgets, remakes)
    assert wrapped == [forgets, forgets, remakes]
    for member in cfg.members:
        pruner.keeps(member.person_id)  # by the member's agent
    assert kept == ["m1"] + ["main"] * len(rest)


# ---- #494: after the upgrade into members' agents, people's sessions left on main go once ----------------------------
def test_person_sessions_on_main_are_pruned(tmp_path):
    from klepa_core.host.sessions import prune_person_sessions

    layout, _ = setup(tmp_path)
    people = ["agent:main:telegram:direct:111", "agent:main:telegram:direct:111:thread:111:7"]
    others = ["agent:main:klepa-job:5", "agent:m1:telegram:direct:111", "agent:m1:klepa-say:9"]
    gateway = Jobs([*people, *others], delete={"ok": True, "archived": []})
    assert prune_person_sessions(gateway, layout) is True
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

    layout, _ = setup(tmp_path)
    people = [f"agent:main:telegram:direct:{n}" for n in range(150)]
    gateway = Jobs(people, delete={"ok": True, "archived": []}, page=100)
    assert prune_person_sessions(gateway, layout) is True
    lists = [params for call, params in gateway.calls if call == "sessions.list"]
    assert lists == [{"limit": 100, "offset": 0}, {"limit": 100, "offset": 100}]
    assert len([call for call, _ in gateway.calls if call == "sessions.delete"]) == 150


def test_reminder_words_left_on_main_go_with_the_prune(tmp_path):
    """Review of #513: a reminder's words that ended just before the upgrade ran on main; their session goes too."""
    from klepa_core.host.sessions import prune_person_sessions

    layout, _ = setup(tmp_path)
    gateway = Jobs(["agent:main:klepa-say:9", "agent:m1:klepa-say:10"], delete={"ok": True, "archived": []})
    assert prune_person_sessions(gateway, layout) is True
    deleted = [params["key"] for call, params in gateway.calls if call == "sessions.delete"]
    assert deleted == ["agent:main:klepa-say:9"]


LINK_JOBS = ["agent:main:klepa-link:7", "agent:main:klepa-link:x", "agent:main:klepa-link:8"]


def test_delete_links_leaves_no_copy_and_tells_whose_sessions_it_found(tmp_path):
    """#737: what an earlier Core left, and whether all of it is gone. A purge wants the session's id, and leaves no
    compressed copy in OpenClaw's database, as every other delete does (#702)."""
    layout, _ = setup(tmp_path)
    others = [KEY, "agent:main:klepa-job:9"]
    gateway = Jobs([*others, *LINK_JOBS])
    assert module.delete_links(gateway, layout) == ([7, 8], True)
    assert [params for method, params in gateway.calls if method == "sessions.delete"] == [
        {"key": key, "purge": True, "expectedSessionId": f"id-{n}"} for n, key in enumerate(LINK_JOBS, 2)
    ]
    assert module.delete_links(Jobs(others), layout) == ([], True)
    assert module.delete_links(Jobs(LINK_JOBS, delete={"ok": False}), layout) == ([], False)
    assert module.delete_links(Jobs(LINK_JOBS, refuses="sessions.delete"), layout) == ([], False)
    assert module.delete_links(Jobs(LINK_JOBS, refuses="sessions.list"), layout) == ([], False)


def test_delete_links_takes_those_asked_for(tmp_path):
    layout, _ = setup(tmp_path)
    gateway = Jobs(LINK_JOBS)
    assert module.delete_links(gateway, layout, lambda key: key == LINK_JOBS[2]) == ([8], True)
    assert [params["key"] for method, params in gateway.calls if method == "sessions.delete"] == [LINK_JOBS[2]]


def test_each_lane_deletes_its_own_sessions_alone(tmp_path):
    """#638: the runs that write a look's questions, on the rounds' agent."""
    layout, _ = setup(tmp_path)
    clean = ["agent:rounds:klepa-clean:4", "agent:rounds:klepa-job:5"]
    gateway = Jobs([*LINK_JOBS, *clean])
    assert module.delete_links(gateway, layout, of=module.CLEAN_SESSIONS) == ([4], True)
    assert [params["key"] for method, params in gateway.calls if method == "sessions.delete"] == clean[:1]


def test_one_page_that_cannot_go_holds_no_other(tmp_path):
    layout, _ = setup(tmp_path)
    gateway = Jobs(LINK_JOBS)
    gateway.rows[0]["sessionId"] = None  # the gateway purges none without it
    assert module.delete_links(gateway, layout) == ([8], False)
