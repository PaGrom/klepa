"""Stage 2c-2: the background reader (plan rev 7, Task 6). A reading is a turn of a space's reader peer; Core itself
decides what such a turn may do: look at its own record's page and save its text, for the record's owner, nothing
else."""

import asyncio

import pytest

from helpers import OWNER, SPACES, issue_waiting, reader_of
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.tools import ToolBox, ToolRefused
from klepa_core.privacy import PrivacyJournal
from test_pictures import StubReaders, photo, shown, view
from test_tools import KEY, NOW, signed, store


@pytest.fixture
def box(core_db, tmp_path):
    cfg, conn, _ = core_db
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    outbox = Outbox(conn, None, EventLog(conn), bot="family")
    tools = ToolBox(conn, KEY, persons, names, outbox, tmp_path / "incoming", clock=lambda: NOW)
    tools.readers = {reader_of(space): space for space in SPACES}
    return tools


def reading_run(conn, evidence_id, page, space, run_id="read-1"):
    """A reading, its message in the space's reader chat, and the reader's registered turn for it."""
    peer = reader_of(space)
    reading = conn.execute(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES (?, ?, ?, 'running', ?)",
        (evidence_id, page, space, NOW),
    ).lastrowid
    message = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, (SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message), ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    conn.execute("UPDATE reading SET host_message_id=? WHERE id=?", (message, reading))
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, peer, peer, NOW, message, NOW, NOW + 600),
    )
    return reading, message


def test_a_reading_looks_at_its_own_page_for_the_records_owner(box):
    photo(box.conn, "p1", "member", private=True)  # the member's personal photo: the owner's turns never see it
    reading_run(box.conn, "p1", 1, "personal:member")
    shown(box, StubReaders())
    answer = view(box, {"id": "p1", "size": "large"}, run="read-1")
    assert answer.meta["id"] == "p1"
    row = box.conn.execute("SELECT person_id, chat_id FROM host_picture").fetchone()
    assert (row["person_id"], row["chat_id"]) == ("member", reader_of("personal:member"))


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        ("get", {"id": "p1"}),
        ("search", {"query": "insurance"}),
        ("send_original", {"id": "p1"}),
        ("make_pdf", {"add": ["p1"]}),
        ("view_page", {"id": "p2"}),
        ("view_page", {"id": "p1", "page": 2}),
        ("view_draft", {"draft": 1}),
    ],
)
def test_a_reading_may_do_nothing_else(box, tool, params):
    photo(box.conn, "p1", "owner")
    photo(box.conn, "p2", "owner")
    reading_run(box.conn, "p1", 1, "shared")
    shown(box, StubReaders())
    with pytest.raises(ToolRefused, match="reading"):
        box.call(tool, signed(tool, params, "read-1", "c1"))  # refused before any tool runs


def test_a_superseded_attempt_of_a_reading_may_do_nothing(box):
    photo(box.conn, "p1", "owner")
    reading, _ = reading_run(box.conn, "p1", 1, "shared")
    box.conn.execute("UPDATE reading SET host_message_id = NULL WHERE id = ?", (reading,))
    shown(box, StubReaders())
    with pytest.raises(ToolRefused, match="over"):
        asyncio.run(box.call("view_page", signed("view_page", {"id": "p1"}, "read-1", "c1")))


def test_a_reading_of_a_record_that_left_its_owners_spaces_is_refused(box):
    store(box.conn, "x", "owner", "x.jpg", mime="image/jpeg")
    box.conn.execute("UPDATE evidence SET space_id = 'personal:member', authenticated_subject = 'owner' WHERE id = 'x'")
    reading_run(box.conn, "x", 1, "shared")
    shown(box, StubReaders())
    with pytest.raises(ToolRefused, match="no such record"):
        asyncio.run(box.call("view_page", signed("view_page", {"id": "x"}, "read-1", "c1")))
    assert OWNER  # the owner sent it; a member's personal space is not theirs


# ---- the worker ----
class Gate:
    """The supervisor as the reader asks it."""

    def __init__(self):
        self.running = True
        self.paused = False

    def may_release(self):
        return self.running and not self.paused


class Resets:
    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    async def __call__(self, peer):
        self.calls.append(peer)
        return self.ok


class Alerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append(name)
        return True


async def launched(message_id):
    """The gateway took the unit's job."""
    return True


@pytest.fixture
def worker(core_db):
    from helpers import Clock, host_peers
    from klepa_core.host.queue import HostQueue
    from klepa_core.host.reader import Reader

    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    gate, resets, alerts = Gate(), Resets(), Alerts()
    reader = Reader(conn, queue, gate, resets, launched, EventLog(conn), alerts=alerts, album_quiet=60.0, clock=clock)
    return reader, conn, clock, gate, resets, alerts, queue


def states(conn):
    return {row["evidence_id"] + f"#{row['page']}": row["state"] for row in conn.execute("SELECT * FROM reading")}


def saved(conn, reading_id, evidence_id, page=1):
    """The reading's current attempt saved its page (at the attempt's start)."""
    conn.execute(
        "INSERT OR REPLACE INTO evidence_text(evidence_id, page, text, extractor, created_at, saved_by_reading) "
        "VALUES (?, ?, 'read', 'model', (SELECT started_at FROM reading WHERE id = ?), ?)",
        (evidence_id, page, reading_id, reading_id),
    )


def test_a_reading_is_issued_while_the_host_runs_and_ends_with_its_turn(worker):
    reader, conn, _clock, gate, resets, _, _queue = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    gate.running = False
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "queued"}
    gate.running = True
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}
    reading, message = conn.execute("SELECT id, host_message_id FROM reading").fetchone()
    assert conn.execute("SELECT chat_id FROM host_message WHERE id=?", (message,)).fetchone()[0] == reader_of("shared")
    saved(conn, reading, "p1")
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "done"}
    assert resets.calls == [reader_of("shared")]  # the session is reset before the peer's next reading
    assert conn.execute("SELECT answered_at FROM host_message WHERE id=?", (message,)).fetchone()[0] is not None


def test_a_reading_that_saved_nothing_is_tried_again_with_a_new_message_then_fails_and_is_queued_at_start(worker):
    reader, conn, _clock, _, _resets, _alerts, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    messages = []
    for _ in range(3):
        asyncio.run(reader.step())
        message = conn.execute("SELECT host_message_id FROM reading").fetchone()[0]
        messages.append(message)
        reader.on_reply(message, ok=True, kind=None)  # the turn reached the model and saved nothing
        asyncio.run(reader.step())
    assert len(set(messages)) == 3
    assert states(conn) == {"p1#1": "failed"}
    reader.recover()
    assert states(conn) == {"p1#1": "queued"}


def test_a_busy_provider_backs_the_reading_off(worker):
    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    message = conn.execute("SELECT host_message_id FROM reading").fetchone()[0]
    reader.on_reply(message, ok=False, kind="rate_limit")
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "queued"}
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "queued"}  # not before its back-off
    clock.advance(61)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}


def test_a_turn_the_gateway_never_starts_counts_apart_and_ends_held_with_an_alert(worker, monkeypatch):
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, alerts, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    for _ in range(reader_module.UNCOUNTED_ATTEMPTS):
        asyncio.run(reader.step())
        clock.advance(reader_module.READ_SECONDS + 1)
        reader.tick_running(reader_module.READ_SECONDS + 1)
        asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "failed"}
    assert "reading_stuck" in alerts.raised
    assert conn.execute("SELECT attempts FROM reading").fetchone()[0] == 0


# 1b-4: Core starts each unit itself, through the gateway's agent RPC
def test_a_launched_unit_is_launched_once_and_ends_with_its_turn(worker):
    reader, conn, _clock, _, _, _, _ = worker
    launched = []

    async def launch(message):
        launched.append(message)
        return True

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    reading, message = conn.execute("SELECT id, host_message_id FROM reading").fetchone()
    assert launched == [message]
    saved(conn, reading, "p1")
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "done"}


def test_a_unit_whose_launch_failed_counts_apart_and_backs_off(worker):
    reader, conn, _, _, _, _, _ = worker
    launches = []

    async def launch(message):
        launches.append(message)
        return False

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "queued"}
    assert tuple(conn.execute("SELECT uncounted, attempts FROM reading").fetchone()) == (1, 0)
    asyncio.run(reader.step())
    assert len(launches) == 1  # backed off: not tried again at once


@pytest.mark.parametrize("bad", [1, 3])
@pytest.mark.parametrize("how", ["not taken", "refused at its start"])
def test_units_that_are_always_refused_hold_no_other_up_and_are_given_up(worker, how, bad):
    """Its own trouble, not the gateway's: the others are launched between its tries, and only then do these count."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, alerts, _ = worker
    launches = []

    async def launch(message):
        row = conn.execute("SELECT evidence_id FROM reading WHERE host_message_id = ?", (message,)).fetchone()
        name = "facts" if row is None else row[0]  # an extraction waits for the readings, not for a refused one
        launches.append(name)
        if not name.startswith("bad"):
            if row is not None:
                saved(conn, reader.current.reading_id, name)
            reader.on_reply(message, ok=True, kind=None)
        elif how == "refused at its start":
            reader.on_reply(message, ok=False, kind=reader_module.BLOCKED)
        return not name.startswith("bad") or how == "refused at its start"

    reader.launch = launch
    for index in range(bad):
        photo(conn, f"bad{index}", "owner")
        conn.execute("UPDATE evidence SET received_at = 'z' WHERE id = ?", (f"bad{index}",))  # the newest: first
        reader.queue_reading(f"bad{index}", 1)
    for minute in range(900):
        if minute % 20 == 0:  # a photo now and then
            photo(conn, f"p{minute}", "owner")
            reader.queue_reading(f"p{minute}", 1)
        asyncio.run(reader.step())
        clock.advance(60)
    state = states(conn)
    for index in range(bad):
        assert state.pop(f"bad{index}#1") == "failed"
        assert launches.count(f"bad{index}") <= 4 * reader_module.UNCOUNTED_ATTEMPTS
    assert set(state.values()) == {"done"}
    assert "reading_stuck" in alerts.raised


def test_a_parked_unit_waits_no_day_after_a_restart(worker):
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, _, _ = worker

    async def launch(message):
        return False

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    reader.recover()
    assert conn.execute("SELECT not_before FROM reading").fetchone()[0] <= clock() + reader_module.BACKOFF_SECONDS[-1]


def test_a_gateway_that_refuses_every_job_costs_no_unit_its_tries(worker):
    """#338: in a long outage the one waiting document was given up, and its facts never found."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, alerts, _ = worker

    async def launch(message):
        return False

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    for _ in range(3 * reader_module.UNCOUNTED_ATTEMPTS):
        asyncio.run(reader.step())
        clock.advance(max(reader_module.BACKOFF_SECONDS) + 1)
    assert states(conn) == {"p1#1": "queued"}
    assert "reading_stuck" not in alerts.raised
    assert alerts.raised.count("jobs_not_starting") == 1


def test_a_job_core_did_not_ask_for_is_no_refusal_of_the_gateways(worker):
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, alerts, _ = worker

    async def launch(message):
        return None  # no gateway runs

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    for _ in range(reader_module.LAUNCH_ALERT_AFTER):
        asyncio.run(reader.step())
        clock.advance(max(reader_module.BACKOFF_SECONDS) + 1)
    assert "jobs_not_starting" not in alerts.raised


def test_a_job_whose_prompt_was_built_runs_though_its_launch_failed(worker):
    reader, conn, _, _, _, _, _ = worker

    async def launch(message):
        conn.execute(
            "INSERT INTO host_run(run_id, boot_id, host_message_id, prompt_built_at) VALUES (?, 'b', ?, 1)",
            (f"job-{message}", message),
        )
        return False  # no answer came in time

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}  # its end is still to come


def test_a_late_reply_of_an_attempt_already_queued_again_changes_nothing(worker):
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    first = reader.current.message_id
    reader.current.running_seconds = reader_module.READ_SECONDS
    asyncio.run(reader.step())
    clock.advance(1)
    asyncio.run(reader.step())
    assert reader.current is None or reader.current.message_id != first
    before = states(conn)
    reader.on_reply(first, False, "other")
    asyncio.run(reader.step())
    assert states(conn) == before
    assert conn.execute("SELECT attempts FROM reading").fetchone()[0] == 0


def test_a_week_whose_launch_failed_has_had_its_one_chance(worker):
    reader, conn, _clock, _, _, _, _ = worker

    async def launch(message):
        return False

    class Week:
        def old(self, summary):
            return False

    reader.launch, reader.week = launch, Week()
    conn.execute(
        "INSERT INTO week_summary(person_id, week_start, items, template, state, queued_at) "
        "VALUES ('owner', '2026-12-14', '[]', 'x', 'queued', 0)"
    )
    asyncio.run(reader.step())
    assert conn.execute("SELECT state FROM week_summary").fetchone()[0] == "failed"


def test_a_unit_whose_launch_failed_after_its_job_ran_is_settled_by_the_job(worker):
    """Review I1: the CLI's answer failed (a timeout) but the gateway ran the job: what it did stands."""
    reader, conn, _clock, _, _, _, _ = worker

    async def launch(message):
        reading = conn.execute("SELECT id FROM reading WHERE host_message_id = ?", (message,)).fetchone()[0]
        saved(conn, reading, "p1")
        reader.on_reply(message, ok=True, kind=None)
        return False

    reader.launch = launch
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "done"}
    assert tuple(conn.execute("SELECT uncounted, attempts FROM reading").fetchone()) == (0, 0)


def test_a_week_whose_job_wrote_it_is_not_failed_by_a_late_launch_error(worker):
    reader, conn, _clock, _, _, _, _ = worker

    async def launch(message):
        conn.execute("UPDATE week_summary SET state = 'sent'")  # write_week ran before the CLI gave up
        return False

    class Week:
        def old(self, summary):
            return False

    reader.launch, reader.week = launch, Week()
    conn.execute(
        "INSERT INTO week_summary(person_id, week_start, items, template, state, queued_at) "
        "VALUES ('owner', '2026-12-14', '[]', 'x', 'queued', 0)"
    )
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    assert conn.execute("SELECT state FROM week_summary").fetchone()[0] == "sent"


def test_a_reading_out_of_time_while_the_provider_is_asked_again_backs_off(worker):
    """OpenClaw asks a busy provider again for longer than a reading has: its end came too late, and the reading was
    started anew at once, five times, then given up."""
    from klepa_core.host import reader as reader_module

    reader, conn, _, _, _, alerts, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    message = reader.current.message_id
    reader.failing = lambda asked: "provider" if asked == message else None
    reader.current.running_seconds = reader_module.READ_SECONDS
    asyncio.run(reader.step())
    row = conn.execute("SELECT state, uncounted, attempts, not_before FROM reading").fetchone()
    assert (row["state"], row["uncounted"], row["attempts"]) == ("queued", 0, 0)
    assert row["not_before"] > reader.clock()
    assert "reading_stuck" not in alerts.raised


def test_a_long_page_saved_in_part_after_a_failed_attempt_is_read_again(worker):
    """The provider was busy once, then the second attempt ran out of time while it saved: a part is not the page."""
    from klepa_core.host import reader as reader_module

    reader, conn, _, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    saved(conn, conn.execute("SELECT id FROM reading").fetchone()[0], "p1")
    reader.failing = lambda asked: "provider"
    reader.current.running_seconds = reader_module.READ_SECONDS
    asyncio.run(reader.step())
    row = conn.execute("SELECT state, attempts FROM reading").fetchone()
    assert (row["state"], row["attempts"]) == ("running", 1)  # another attempt, issued at once


def test_failed_launches_pause_every_unit_and_tell_the_owner_once(worker):
    """Review I2: a gateway that refuses every job is no unit's fault: the reader waits as a whole, and says so."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, alerts, _ = worker
    launches = []

    async def launch(message):
        launches.append(message)
        return False

    reader.launch = launch
    for name in ("p1", "p2", "p3", "p4"):
        photo(conn, name, "owner")
        reader.queue_reading(name, 1)
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    assert len(launches) == 1  # the next unit waits too
    for _ in range(reader_module.LAUNCH_ALERT_AFTER - 1):
        clock.advance(max(reader_module.BACKOFF_SECONDS) + 1)
        asyncio.run(reader.step())
    assert len(launches) == reader_module.LAUNCH_ALERT_AFTER
    assert alerts.raised.count("jobs_not_starting") == 1

    async def works(message):
        launches.append(message)
        return True

    reader.launch = works
    clock.advance(max(reader_module.BACKOFF_SECONDS) + 1)
    asyncio.run(reader.step())
    assert len(launches) == reader_module.LAUNCH_ALERT_AFTER + 1  # one that works ends the wait


def test_a_peer_whose_reset_failed_gets_no_reading(worker):
    reader, conn, clock, _, resets, alerts, _ = worker
    photo(conn, "p1", "owner")
    photo(conn, "p2", "owner")
    reader.queue_reading("p1", 1)
    reader.queue_reading("p2", 1)
    asyncio.run(reader.step())
    reading, message = conn.execute("SELECT id, host_message_id FROM reading WHERE evidence_id='p1'").fetchone()
    saved(conn, reading, "p1")
    reader.on_reply(message, ok=True, kind=None)
    resets.ok = False
    for _ in range(5):
        asyncio.run(reader.step())
        clock.advance(1801)  # past the longest back-off
    assert states(conn)["p2#1"] == "queued"
    assert "reader_reset_failed" in alerts.raised
    resets.ok = True
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    assert states(conn)["p2#1"] == "running"


def test_people_go_first_and_photos_before_deep_pages(worker):
    reader, conn, clock, _, _, _, _ = worker
    store(conn, "scan", "owner", "s.pdf")
    for page in (1, 2, 3):
        reader.queue_reading("scan", page)
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, registered_at, expires_at) "
        "VALUES ('person', 'b', ?, ?, ?, ?, ?)",
        (OWNER, OWNER, clock(), clock(), clock() + 600),
    )
    asyncio.run(reader.step())
    assert "running" not in states(conn).values()  # a person's turn is live
    conn.execute("UPDATE host_run SET ended_at = ? WHERE run_id = 'person'", (clock(),))
    asyncio.run(reader.step())
    running = [key for key, state in states(conn).items() if state == "running"]
    assert running in (["scan#1"], ["p1#1"])  # first pages first: a page 2 waits for every page 1


def test_an_album_not_yet_quiet_is_read_later(worker):
    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "a1", "owner", album="g1", received="2027-01-15T08:00:00Z")  # helpers.Clock starts here
    reader.queue_reading("a1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"a1#1": "queued"}
    clock.advance(61)
    asyncio.run(reader.step())
    assert states(conn) == {"a1#1": "running"}


# ---- save_text: the reader's only write ----
def looked(box, record, page=1, run="read-1", call="look", size="large"):
    return view(box, {"id": record, "page": page, "size": size}, run=run, call=call)


def save(box, record, text, page=1, part=1, run="read-1", call="save"):
    params = {"id": record, "page": page, "part": part, "text": text}
    return box.call("save_text", signed("save_text", params, run, call))


def conversation(box, run="talk-1"):
    from test_tools import issue

    issue(box.conn, OWNER, run)
    return run


def test_a_reading_saves_the_page_it_looked_at_and_get_and_search_find_it(box):
    photo(box.conn, "p1", "owner")
    reading, _ = reading_run(box.conn, "p1", 1, "shared")
    shown(box, StubReaders())
    box.model = "anthropic/claude-opus-5-5"
    looked(box, "p1")
    assert save(box, "p1", "Rental agreement between the parties") == {"saved": True, "id": "p1", "page": 1}
    assert save(box, "p1", "signed on the first of March", part=2, call="save2")["saved"] is True
    row = box.conn.execute(
        "SELECT text, extractor, saved_by_reading FROM evidence_text WHERE evidence_id='p1'"
    ).fetchone()
    assert row["text"] == "Rental agreement between the parties\nsigned on the first of March"
    assert row["extractor"] == "model anthropic/claude-opus-5-5"
    assert row["saved_by_reading"] == reading
    talk = conversation(box)
    got = box.call("get", signed("get", {"id": "p1"}, talk, "g1"))
    assert got["text_status"] == "read"
    assert "Rental agreement" in got["text"]
    found = box.call("search", signed("search", {"query": "rental"}, talk, "s1"))
    assert [(r["id"], r.get("page")) for r in found["results"]] == [("p1", 1)]
    assert box.conn.execute("SELECT state FROM evidence WHERE id='p1'").fetchone()[0] == "processed"
    assert box.conn.execute("SELECT data FROM event_log WHERE kind='text_saved'").fetchone() is not None


def test_a_reading_saves_only_after_a_large_look(box):
    photo(box.conn, "p1", "owner")
    reading_run(box.conn, "p1", 1, "shared")
    shown(box, StubReaders())
    with pytest.raises(ToolRefused, match="view_page"):
        save(box, "p1", "text")
    looked(box, "p1", size="small")
    with pytest.raises(ToolRefused, match="view_page"):
        save(box, "p1", "text", call="save2")


def test_a_pdf_page_is_saved_only_where_pdftotext_found_nothing(box):
    store(box.conn, "doc", "owner", "d.pdf")
    box.conn.execute("INSERT INTO scan_page(evidence_id, page) VALUES ('doc', 2)")
    reading_run(box.conn, "doc", 1, "shared", run_id="read-1")
    reading_run(box.conn, "doc", 2, "shared", run_id="read-2")
    shown(box, StubReaders())
    looked(box, "doc", page=1, run="read-1")
    with pytest.raises(ToolRefused, match="exact text"):
        save(box, "doc", "a paraphrase", page=1, run="read-1")
    looked(box, "doc", page=2, run="read-2", call="look2")
    assert save(box, "doc", "the scanned page", page=2, run="read-2", call="save2")["saved"] is True


def test_no_persons_turn_saves_a_text(box):
    photo(box.conn, "p1", "owner")
    talk = conversation(box)
    with pytest.raises(ToolRefused, match="only a background reading"):
        box.call("save_text", signed("save_text", {"id": "p1", "page": 1, "part": 1, "text": "x"}, talk, "c1"))


def test_a_record_that_moved_away_after_the_look_is_not_written(box):
    photo(box.conn, "p1", "owner")
    reading_run(box.conn, "p1", 1, "shared")
    shown(box, StubReaders())
    looked(box, "p1")
    box.conn.execute("UPDATE evidence SET space_id = 'personal:member' WHERE id = 'p1'")
    with pytest.raises(ToolRefused, match="no such record"):
        save(box, "p1", "text")
    assert box.conn.execute("SELECT COUNT(*) FROM evidence_text").fetchone()[0] == 0


def test_a_text_too_long_for_one_part_is_refused_with_how_to_save_it(box):
    photo(box.conn, "p1", "owner")
    reading_run(box.conn, "p1", 1, "shared")
    shown(box, StubReaders())
    looked(box, "p1")
    with pytest.raises(ToolRefused, match="shorter part"):
        save(box, "p1", "x" * 12_500)


def test_a_saved_page_refreshes_the_pdf_made_of_it_and_only_the_latest_is_found(box):
    import json

    from klepa_core.search import index_pages

    for record in ("p1", "p2"):
        photo(box.conn, record, "owner")
    for pdf, indexed in (("old", False), ("new", True)):
        store(box.conn, pdf, "owner", f"{pdf}.pdf")
        box.conn.execute(
            "UPDATE evidence SET channel = 'core', derived_from = ? WHERE id = ?", (json.dumps(["p1", "p2"]), pdf)
        )
        if indexed:
            index_pages(box.conn, pdf, ["", ""])
        else:  # an older version: _build took all its rows out of the index
            box.conn.execute("DELETE FROM evidence_fts WHERE evidence_id = ?", (pdf,))
    reading_run(box.conn, "p2", 1, "shared")
    shown(box, StubReaders())
    looked(box, "p2")
    save(box, "p2", "quarterly invoice")
    texts = {r[0]: r[1] for r in box.conn.execute("SELECT evidence_id, text FROM evidence_text WHERE page = 2")}
    assert texts == {"old": "quarterly invoice", "new": "quarterly invoice"}
    talk = conversation(box)
    found = box.call("search", signed("search", {"query": "quarterly"}, talk, "s1"))
    assert sorted(r["id"] for r in found["results"]) == ["new", "p2"]


def test_the_reader_finds_what_to_read_photos_without_text_and_scanned_pages(worker):
    """Readings come from what Core stored: a photo whose job drew its picture and has no text, and each scanned page
    of a PDF; nothing already read or saved, nothing twice; also what came before the reader ran."""
    reader, conn, _clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    photo(conn, "p2", "owner")
    store(conn, "scan", "owner", "s.pdf")
    for record, kind in (("p1", "image"), ("p2", "image"), ("scan", "pdf")):
        conn.execute(
            "INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, ?, 'done', 1, 0)", (record, kind)
        )
    conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES ('p2', 1, 'x', 'm', 0)"
    )
    conn.execute("INSERT INTO scan_page(evidence_id, page) VALUES ('scan', 2), ('scan', 3)")
    reader.backfill()
    reader.backfill()
    queued = sorted((r["evidence_id"], r["page"]) for r in conn.execute("SELECT * FROM reading"))
    assert queued == [("p1", 1), ("scan", 2), ("scan", 3)]


# ---- final review fixes ----
def test_the_readers_alerts_are_known_to_the_owners_alerts_and_have_their_texts(core_db, make_config):
    """Final review I1: a stuck reading and a reset that keeps failing reach the owner through Core's real alerts, in
    every language."""
    from klepa_core.alerts import Alerts
    from klepa_core.locale import load_locale

    _, conn, _ = core_db
    alerts = Alerts(conn, None, EventLog(conn), make_config())
    assert alerts.raise_("reading_stuck") is False  # nobody to tell yet, but a known class
    assert alerts.raise_("reader_reset_failed") is False
    assert alerts.raise_("jobs_not_starting") is False
    for code in ("en", "ru", "sr", "uk"):
        locale = load_locale(code)
        assert locale.service_text("alert_reading_stuck")
        assert locale.service_text("alert_reader_reset_failed")
        assert locale.service_text("alert_jobs_not_starting")


def tool_call(conn, message, seconds_ago, clock):
    """The reading's turn called a tool `seconds_ago`."""
    run = f"run-{message}"
    conn.execute(
        "INSERT OR IGNORE INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
        "registered_at, expires_at) VALUES (?, 'b', 1, 1, 0, ?, 0, ?)",
        (run, message, clock() + 600),
    )
    conn.execute(
        "INSERT INTO host_tool_call(run_id, tool_call_id, tool, used_at) VALUES (?, ?, 'save_text', ?)",
        (run, f"c{seconds_ago}-{clock()}", clock() - seconds_ago),
    )


def test_a_reading_that_keeps_saving_past_its_time_ends_after_its_attempts_keeping_its_text(worker):
    """Final review I2: a turn that saved parts and outlives its time counts as an attempt; after three the text it
    saved is kept and the reading is done, never read again and again."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    for _ in range(reader_module.COUNTED_ATTEMPTS):
        asyncio.run(reader.step())
        reading, message = conn.execute("SELECT id, host_message_id FROM reading").fetchone()
        saved(conn, reading, "p1")  # each attempt saves its parts anew
        tool_call(conn, message, 0, clock)  # still calling its tools
        reader.tick_running(reader_module.READ_SECONDS + 1)
        asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "done"}
    assert conn.execute("SELECT COUNT(*) FROM evidence_text WHERE evidence_id = 'p1'").fetchone()[0] == 1


def issued(reader, conn):
    asyncio.run(reader.step())
    return conn.execute("SELECT id, host_message_id FROM reading").fetchone()


def test_a_busy_provider_or_a_refused_key_never_uses_up_the_readings_attempts(worker):
    """#94 M1: only a turn that reached the model and saved nothing counts; busy and auth replies back off."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    for kind, wait in (("rate_limit", 0), ("provider", 61), ("auth", 601), ("timeout", 1801)):  # #419: all wait
        clock.advance(wait)
        _, message = issued(reader, conn)
        reader.on_reply(message, ok=False, kind=kind)
        asyncio.run(reader.step())
        assert tuple(conn.execute("SELECT state, attempts FROM reading").fetchone()) == ("queued", 0)
    clock.advance(reader_module.BUSY_PAUSE_SECONDS[-1] + 1)
    _, message = issued(reader, conn)
    reader.on_reply(message, ok=True, kind=None)  # reached the model, saved nothing: one attempt of three
    asyncio.run(reader.step())  # and it is tried again at once
    assert tuple(conn.execute("SELECT state, attempts FROM reading").fetchone()) == ("running", 1)


def test_text_an_earlier_attempt_saved_never_ends_the_current_one_as_done(worker):
    """#94 M2: an attempt that saved and outlived its time leaves its text; the next attempt, which saves nothing and
    fails, is a failed attempt, not a done reading."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    reading, message = issued(reader, conn)
    saved(conn, reading, "p1")
    tool_call(conn, message, 0, clock)
    reader.tick_running(reader_module.READ_SECONDS + 1)
    clock.advance(1)
    asyncio.run(reader.step())  # an attempt; tried again at once, with a new message
    again = conn.execute("SELECT state, attempts, host_message_id FROM reading").fetchone()
    assert (again["state"], again["attempts"]) == ("running", 1)
    assert again["host_message_id"] != message
    reader.on_reply(again["host_message_id"], ok=False, kind="other")
    asyncio.run(reader.step())
    assert tuple(conn.execute("SELECT state, attempts FROM reading").fetchone()) == ("running", 2)  # not done


def test_a_record_deleted_after_its_reading_was_queued_is_never_issued(worker):
    """#94 M3: the reading is cancelled, not handed to a turn the tool would refuse."""
    reader, conn, _clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    conn.execute("UPDATE evidence SET state = 'deleted' WHERE id = 'p1'")
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "cancelled"}
    assert conn.execute("SELECT COUNT(*) FROM host_message WHERE kind = 'reading'").fetchone()[0] == 0


def test_a_reading_no_reader_served_is_read_once_a_reader_serves_its_space_again(worker, core_db):
    """#94 M8: a space without a reader (a member removed) cancels its readings; after a restart with a reader for it
    (the member added back) they are queued again."""
    from helpers import HOST_KEY
    from klepa_core.host.peers import Peers
    from klepa_core.host.queue import HostQueue
    from klepa_core.host.reader import Reader

    reader, conn, clock, gate, resets, alerts, _ = worker
    cfg, _, journal = core_db
    none = HostQueue(conn, journal, cfg.members_by_telegram_id(), Peers(HOST_KEY), clock=clock)
    alone = Reader(conn, none, gate, resets, launched, EventLog(conn), alerts=alerts, clock=clock)
    photo(conn, "p1", "owner")
    alone.queue_reading("p1", 1)
    asyncio.run(alone.step())
    assert states(conn) == {"p1#1": "cancelled"}
    reader.recover()  # Core started again, with a reader for the space
    assert states(conn) == {"p1#1": "queued"}
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}


def test_a_reading_running_when_core_stopped_is_queued_again_with_its_message_retired(worker):
    """#94 M6 (the plan's "restart in the middle"): the next start queues it again; a new attempt gets a new message."""
    reader, conn, _clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    _, message = issued(reader, conn)
    reader.current = None  # Core stopped
    reader.recover()
    assert tuple(conn.execute("SELECT state, host_message_id FROM reading").fetchone()) == ("queued", None)
    assert conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (message,)).fetchone()[0] is not None
    _, again = issued(reader, conn)
    assert again != message


def test_the_reader_is_asked_to_end_with_a_word():
    """A reply ends the reading's turn at once; an empty end gives none."""
    from klepa_core.host.instruction import reader_instruction

    assert "answer with the one word: saved" in reader_instruction()


def test_a_failed_reset_waits_its_back_off_and_is_not_tried_while_the_host_is_held(worker):
    """Final review I3: a reset that failed is not asked again every tick, nor of a gateway that is not running."""
    from klepa_core.host import reader as reader_module

    reader, conn, clock, gate, resets, _, _ = worker
    peer = reader_of("shared")
    conn.execute("INSERT INTO reader_peer(peer_id, needs_reset) VALUES (?, 1)", (peer,))
    resets.ok = False
    asyncio.run(reader.step())
    asyncio.run(reader.step())
    assert resets.calls == [peer]  # once, then its back-off
    clock.advance(reader_module.BACKOFF_SECONDS[0] + 1)
    gate.running = False
    asyncio.run(reader.step())
    assert resets.calls == [peer]  # the host is held: nothing to reset against
    gate.running = True
    asyncio.run(reader.step())
    assert resets.calls == [peer, peer]


def test_nothing_is_begun_while_the_accounts_usage_limit_is_used_up(worker):
    """#1164: each try would fail, and five in a row would tell the owner that no job starts."""
    reader, conn, *_ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    reader.limited = lambda: True
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "queued"}
    reader.limited = lambda: False
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}


def test_the_backlog_is_read_newest_first(worker):
    """Final review I4: after an upgrade, the photos sent last are the ones a person most likely asks about."""
    reader, conn, _clock, _, _, _, _ = worker
    photo(conn, "old", "owner", received="2026-01-01T08:00:00Z")
    photo(conn, "new", "owner", received="2027-01-14T08:00:00Z")
    reader.queue_reading("old", 1)
    reader.queue_reading("new", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"old#1": "queued", "new#1": "running"}


# ---- stage 3b: extractions --------------------------------------------------------------------------------------
def document(conn, record_id="d1", message_id=40):
    from helpers import OWNER, job_of, record

    record(conn, record_id, chat_id=OWNER, message_id=message_id, kind="file", name="a.pdf", mime="application/pdf")
    job_of(conn, record_id, "pdf", "done", "policy 4512, valid until May")


def extractions(conn):
    return [tuple(row) for row in conn.execute("SELECT evidence_id, state FROM extraction ORDER BY id")]


def extraction_message(conn):
    return conn.execute("SELECT host_message_id FROM extraction WHERE state = 'running'").fetchone()[0]


def test_an_extraction_is_issued_only_when_no_reading_waits(worker):
    reader, conn, _clock, _, _, _, _ = worker
    document(conn)
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}
    assert extractions(conn) == [("d1", "queued")]
    reading, message = conn.execute("SELECT id, host_message_id FROM reading").fetchone()
    saved(conn, reading, "p1")
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "running")]
    assert reader.current_kind(reader_of("shared")) == "extraction"


def test_no_extraction_is_issued_while_a_persons_turn_is_live(worker):
    from helpers import OWNER

    reader, conn, clock, _, _, _, _ = worker
    document(conn)
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, registered_at, expires_at) "
        "VALUES ('p', 'b', ?, ?, ?, ?, ?)",
        (OWNER, OWNER, clock(), clock(), clock() + 600),
    )
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]


@pytest.mark.parametrize("facts", [0, 2])
def test_an_extraction_ends_done_when_its_turn_replies(worker, facts):
    reader, conn, _clock, _, resets, _, _ = worker
    document(conn)
    asyncio.run(reader.step())
    message = extraction_message(conn)
    reader.on_reply(message, ok=True, kind=None)
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "done")]
    assert reader.current_kind(reader_of("shared")) is None
    assert conn.execute("SELECT answered_at FROM host_message WHERE id=?", (message,)).fetchone()[0] is not None
    assert resets.calls == [reader_of("shared")]


def test_a_busy_provider_backs_an_extraction_off_without_an_attempt(worker):
    reader, conn, clock, _, _, _, _ = worker
    document(conn)
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=False, kind="rate_limit")
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]
    assert conn.execute("SELECT attempts FROM extraction").fetchone()[0] == 0
    clock.advance(61)
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "running")]


def test_an_extraction_whose_turn_fails_three_times_ends_failed(worker):
    reader, conn, _clock, _, _, _, _ = worker
    document(conn)
    for _ in range(3):
        asyncio.run(reader.step())
        reader.on_reply(extraction_message(conn), ok=False, kind="other")
        asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "failed")]


def test_a_restart_queues_a_running_extraction_again(worker):
    reader, conn, _clock, _, _, _, _ = worker
    document(conn)
    asyncio.run(reader.step())
    message = extraction_message(conn)
    reader.recover()
    assert extractions(conn) == [("d1", "queued")]
    assert conn.execute("SELECT answered_at FROM host_message WHERE id=?", (message,)).fetchone()[0] is not None


def test_the_served_task_names_the_record_and_the_tool(worker):
    reader, conn, _clock, _, _, _, queue = worker
    document(conn)
    asyncio.run(reader.step())
    [message] = issue_waiting(queue)
    update = {"message": message}
    assert update["message"]["text"] == (
        "Find the facts of record d1 that matter to the family and remember each with klepa__remember, quoting the "
        "record. Then answer with the one word: done."
    )


# ---- stage 3b: an extraction's turn --------------------------------------------------------------------------------
def extraction_run(conn, evidence_id, space, run_id="ext-1", state="running", text_hash="h"):
    """An extraction, its message in the space's reader chat, and the reader's registered turn for it."""
    peer = reader_of(space)
    extraction = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES (?, ?, ?, ?, ?)",
        (evidence_id, text_hash, space, state, NOW),
    ).lastrowid
    message = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, (SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message), ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    conn.execute("UPDATE extraction SET host_message_id=? WHERE id=?", (message, extraction))
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, peer, peer, NOW, message, NOW, NOW + 600),
    )
    return extraction


def read_document(box, record_id, person="owner", private=False, text="Policy 4512 is valid until 07.05.2027."):
    from klepa_core.knowledge import Knowledge

    store(box.conn, record_id, person, f"{record_id}.pdf", private=private)
    box.conn.execute(
        "INSERT INTO evidence_text(evidence_id, page, text, extractor, created_at) VALUES (?, 1, ?, 'pdf', 1)",
        (record_id, text),
    )
    box.conn.execute("INSERT INTO job(evidence_id, kind, state, pages, created_at) VALUES (?, 'pdf', 'done', 1, 1)",
                     (record_id,))  # fmt: skip
    if box.knowledge is None:
        from klepa_core.host.messages import OwnMessages
        from klepa_core.journal import InboundJournal

        box.knowledge = Knowledge(box.conn, EventLog(box.conn))
        box.messages = OwnMessages(box.conn, InboundJournal(box.incoming_dir.parent / "inbound-journal.db"))


def remembered(box, record_id, call="r1", quote="Policy 4512 is valid until 07.05.2027.", run="ext-1", **extra):
    params = {"statement": "Policy 4512 is valid until 07.05.2027.", "quote": quote, "record": record_id} | extra
    return box.call("remember", signed("remember", params, run, call))


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        ("get", {"id": "other"}),
        ("view_page", {"id": "other"}),
        ("search", {"query": "policy"}),
        ("send_original", {"id": "doc"}),
        ("learn_habit", {"kind": "style", "value": "short", "quote": "x"}),
        ("forget", {"items": ["fact:1"]}),
        ("save_text", {"id": "doc", "page": 1, "part": 1, "text": "x"}),
        ("remember", {"statement": "s", "quote": "q", "record": "other"}),
        ("remember", {"statement": "s", "quote": "q"}),
    ],
)
def test_an_extraction_may_touch_only_its_own_record(box, tool, params):
    read_document(box, "doc")
    read_document(box, "other")
    extraction_run(box.conn, "doc", "shared")
    with pytest.raises(ToolRefused, match="extraction"):
        box.call(tool, signed(tool, params, "ext-1", "c1"))


def test_a_letter_makes_nobody_a_secret(box):
    """#1034: the reading of somebody's own letter may say `private`, for the letter may ask it: they did not."""
    read_document(box, "doc", private=True)
    extraction_run(box.conn, "doc", "personal:owner")
    remembered(box, "doc", private=True)
    assert tuple(box.conn.execute("SELECT space_id, by_core FROM fact").fetchone()) == ("personal:owner", 1)


def test_an_extraction_reads_and_remembers_its_own_record(box):
    read_document(box, "doc")
    extraction = extraction_run(box.conn, "doc", "shared")
    assert box.call("get", signed("get", {"id": "doc"}, "ext-1", "c1"))["id"] == "doc"
    answer = remembered(box, "doc")
    assert answer["status"] == "remembered"
    fact = box.conn.execute("SELECT key, status, derived_under_external FROM fact").fetchone()
    assert (fact["status"], fact["derived_under_external"]) == ("extracted", 1)
    touched = box.conn.execute("SELECT extraction_id, fact_key FROM extraction_fact").fetchall()
    assert [tuple(row) for row in touched] == [(extraction, fact["key"])]


def test_a_personal_records_facts_stay_personal(box):
    read_document(box, "doc", person="member", private=True)
    extraction_run(box.conn, "doc", "personal:member")
    assert remembered(box, "doc")["space"] == "personal"
    assert box.conn.execute("SELECT space_id FROM fact").fetchone()[0] == "personal:member"


def keep_private(box, person="owner", **extra):
    from klepa_core.knowledge import RecordSource

    text = "Policy 4512 is valid until 07.05.2027."
    fact = {"statement": "the policy ends on 2027-05-07", "quote": "valid until 07.05.2027", "entity": "my policy",
            "field_kind": "date:expiry", "field_value": "2027-05-07"} | extra  # fmt: skip
    return box.knowledge.remember(
        person=person, space=f"personal:{person}", source=RecordSource("doc", 1, text), external=True, **fact
    )


DATED = {"about": "Policy 4512", "field": "date", "what": "end", "value": "2027-05-07"}


@pytest.mark.parametrize(
    ("kept", "read"),
    [
        ({}, DATED),  # the same day, whatever each calls the thing and the field
        ({}, {}),  # its words, within the ones the reading quotes
        ({"field_kind": None, "field_value": None, "entity": None}, {"quote": "until 07.05.2027"}),
        # a shorter part of the words, with the day in it: no value, or one of another kind (the review)
        ({}, {"statement": "The policy runs until 07.05.2027", "quote": "until 07.05.2027"}),
        ({}, {"quote": "07.05.2027", "field": "other", "value": "07.05.2027"}),
    ],
)
def test_the_reading_of_a_record_does_not_share_what_its_sender_kept_private(box, kept, read):
    """#739: the family's reader came to the same page a minute later and remembered it for everyone."""
    read_document(box, "doc")
    keep_private(box, **kept)
    extraction_run(box.conn, "doc", "shared")
    answer = remembered(box, "doc", **read)
    assert answer["status"] == "left out"
    assert "fact" not in answer
    assert box.conn.execute("SELECT COUNT(*) FROM fact WHERE space_id = 'shared'").fetchone()[0] == 0
    assert box.conn.execute("SELECT COUNT(*) FROM extraction_fact").fetchone()[0] == 0


def test_the_rest_of_the_record_is_still_the_familys(box):
    read_document(box, "doc")
    keep_private(box)
    extraction_run(box.conn, "doc", "shared")
    number = {"statement": "The policy's number is 4512", "quote": "Policy 4512", "about": "policy", "field": "number",
              "value": "4512"}  # fmt: skip
    assert remembered(box, "doc", **number)["status"] == "remembered"


def test_a_short_number_kept_private_is_not_read_back_with_the_rest(box):
    """#944: the room was the person's alone, and another reading joined it to what is the family's."""
    from klepa_core.knowledge import RecordSource

    text = "Dentist, 20.01.2027. Room 7. Bring the insurance card and 7 photos."
    read_document(box, "doc", text=text)
    box.knowledge.remember(
        person="owner", space="personal:owner", source=RecordSource("doc", 1, text), external=True, field_value="7",
        statement="The dentist is in room 7", quote="20.01.2027. Room 7.", entity="dentist", field_kind="number:room",
    )  # fmt: skip
    extraction_run(box.conn, "doc", "shared")
    joined = {"statement": "Bring the card to the dentist", "quote": "Room 7. Bring the insurance card"}
    assert remembered(box, "doc", **joined)["status"] == "left out"
    by_the_statement = {"statement": "Bring 7 photos to room 7", "quote": "Bring the insurance card and 7 photos"}
    assert remembered(box, "doc", call="r3", **by_the_statement)["status"] == "left out"
    rest = {"statement": "Bring the card and 7 photos", "quote": "Bring the insurance card and 7 photos"}
    assert remembered(box, "doc", call="r2", **rest)["status"] == "remembered"


def test_another_fact_of_the_same_sentence_opens_nothing(box):
    """The family's fact quotes a part of the same line: it is not the one kept private."""
    read_document(box, "doc")
    extraction_run(box.conn, "doc", "shared")
    remembered(box, "doc", statement="The policy's number is 4512", quote="Policy 4512", field="number", value="4512",
               about="policy")  # fmt: skip
    keep_private(box)
    assert remembered(box, "doc", call="r2")["status"] == "left out"


def test_another_members_private_copy_takes_nothing_from_the_family(box):
    read_document(box, "doc")
    keep_private(box, person="member")
    extraction_run(box.conn, "doc", "shared")
    assert remembered(box, "doc", **DATED)["status"] == "remembered"


@pytest.mark.parametrize("read", [DATED, {"quote": "until 07.05.2027"}])
def test_a_private_fact_forgotten_since_is_left_out_as_before(box, read):
    """#1101: "only for me" and then "forget it" never means "tell the others". Until then it held nothing back."""
    read_document(box, "doc")
    box.knowledge.journal = PrivacyJournal(box.conn, KEY)
    key = keep_private(box).key
    box.knowledge.forget(["personal:owner"], "owner", f"fact:{key}")
    extraction_run(box.conn, "doc", "shared")
    assert remembered(box, "doc", **read)["status"] == "left out"
    assert not box.conn.execute("SELECT 1 FROM fact WHERE space_id = 'shared'").fetchall()
    number = {"statement": "The policy's number is 4512", "quote": "Policy 4512", "field": "number", "value": "4512"}
    assert remembered(box, "doc", call="r2", about="policy", **number)["status"] == "remembered"


def test_opened_to_everyone_since_it_leaves_nothing_out(box):
    """Forgotten and then told to the family after all: it holds back no other fact of that day."""
    from klepa_core.knowledge import MessageSource

    read_document(box, "doc")
    box.knowledge.journal = PrivacyJournal(box.conn, KEY)
    key = keep_private(box).key
    box.knowledge.forget(["personal:owner"], "owner", f"fact:{key}")
    text = "for everyone: my policy is valid until 07.05.2027"
    box.knowledge.remember(
        person="owner", space="shared", source=MessageSource(OWNER, 12, text), external=False, quote=text,
        statement="the policy ends on 2027-05-07", entity="my policy", field_kind="date:expiry",
        field_value="2027-05-07",
    )  # fmt: skip
    extraction_run(box.conn, "doc", "shared")
    premium = {"statement": "The premium is due on 7 May 2027", "quote": "until 07.05.2027", "about": "premium"}
    assert remembered(box, "doc", **premium, field="date", what="due", value="2027-05-07")["status"] == "remembered"


def test_what_the_family_knows_counts_as_read_again_beside_a_forgotten_one(box):
    """Else a new reading would hide it as gone from the text."""
    read_document(box, "doc")
    box.knowledge.journal = PrivacyJournal(box.conn, KEY)
    extraction_run(box.conn, "doc", "shared")
    known = remembered(box, "doc", statement="The premium is due on 7 May 2027", quote="until 07.05.2027",
                       about="premium", field="date", what="due", value="2027-05-07")["fact"]  # fmt: skip
    key = keep_private(box).key
    box.knowledge.forget(["personal:owner"], "owner", f"fact:{key}")
    second = extraction_run(box.conn, "doc", "shared", run_id="ext-2", text_hash="h2")
    text = {"record": "doc", "statement": "the policy ends on 2027-05-07", "quote": "valid until 07.05.2027"}
    assert box.call("remember", signed("remember", text | DATED, "ext-2", "c9"))["status"] == "left out"
    seen = box.conn.execute("SELECT fact_key FROM extraction_fact WHERE extraction_id = ?", (second,)).fetchall()
    assert [f"fact:{row[0]}" for row in seen] == [known]


def test_the_same_day_from_another_place_of_the_record_is_left_out(box):
    read_document(box, "doc", text="Policy 4512 is valid until 07.05.2027.\n\nEnd of cover: 7 May 2027.")
    keep_private(box)
    extraction_run(box.conn, "doc", "shared")
    again = remembered(box, "doc", statement="The cover ends on 7 May 2027", quote="End of cover: 7 May 2027")
    assert again["status"] == "left out"


def test_the_familys_other_fact_of_that_day_opens_nothing(box):
    """A premium due the same day is known to the family: that tells it nothing of the policy."""
    text = "Policy 4512 is valid until 07.05.2027. The premium is due on 07.05.2027."
    read_document(box, "doc", text=text)
    extraction_run(box.conn, "doc", "shared")
    remembered(box, "doc", statement="The premium is due on 2027-05-07", quote="premium is due on 07.05.2027",
               about="premium", field="date", value="2027-05-07")  # fmt: skip
    keep_private(box)
    assert remembered(box, "doc", call="r2", **DATED)["status"] == "left out"
    shared = box.conn.execute("SELECT statement FROM fact WHERE space_id = 'shared'").fetchall()
    assert [row[0] for row in shared] == ["The premium is due on 2027-05-07"]


def test_what_the_family_knows_already_stays_known_when_the_record_is_read_again(box):
    """Left out with nothing said of it, it would be retired as gone from the text, and a member may have seen it."""
    read_document(box, "doc")
    extraction_run(box.conn, "doc", "shared")
    first = remembered(box, "doc", **DATED)
    keep_private(box)
    again = extraction_run(box.conn, "doc", "shared", run_id="ext-2", text_hash="h2")
    answer = remembered(box, "doc", run="ext-2", call="r2", **DATED)
    assert answer["status"] == "left out"
    assert "fact" not in answer
    assert seen_by(box, again) == {first["fact"]}


def seen_by(box, extraction):
    rows = box.conn.execute("SELECT fact_key, created FROM extraction_fact WHERE extraction_id = ?", (extraction,))
    return {f"fact:{key}" for key, created in rows if not created}


@pytest.mark.parametrize("value", [{}, DATED])
def test_what_the_family_knows_stays_known_when_it_is_read_at_another_place(box, value):
    """The review: the date stood twice in the paper, and the family's was hidden as gone from it. Every fact of that
    day stays: which of them the reading means nobody can tell."""
    text = "Policy 4512 is valid until 07.05.2027.\n\nThe premium is due on 07.05.2027.\n\nExpiry: 07.05.2027."
    read_document(box, "doc", text=text)
    first = extraction_run(box.conn, "doc", "shared")
    remembered(box, "doc", statement="The premium is due on 2027-05-07", quote="premium is due on 07.05.2027",
               about="premium", field="date", value="2027-05-07")  # fmt: skip
    remembered(box, "doc", call="r2", statement="It is valid until 07.05.2027", quote="valid until 07.05.2027", **DATED)
    known = {f"fact:{row[0]}" for row in box.conn.execute("SELECT key FROM fact WHERE space_id = 'shared'")}
    assert len(known) == 2
    box.conn.execute("UPDATE extraction SET state = 'done' WHERE id = ?", (first,))
    keep_private(box)
    again = extraction_run(box.conn, "doc", "shared", run_id="ext-2", text_hash="h2")
    read = {"statement": "It expires on 07.05.2027", "quote": "Expiry: 07.05.2027"} | value
    assert remembered(box, "doc", run="ext-2", call="r3", **read)["status"] == "left out"
    assert seen_by(box, again) == known


def test_a_fact_left_out_keeps_no_other_of_its_sentence(box):
    """The number was not read this time: that a date of the same line was says nothing of it."""
    read_document(box, "doc")
    first = extraction_run(box.conn, "doc", "shared")
    remembered(box, "doc", statement="The policy's number is 4512", field="number", value="4512", about="policy")
    box.conn.execute("UPDATE extraction SET state = 'done' WHERE id = ?", (first,))
    keep_private(box)
    again = extraction_run(box.conn, "doc", "shared", run_id="ext-2", text_hash="h2")
    left = remembered(box, "doc", run="ext-2", call="r2", quote="valid until 07.05.2027", **DATED)
    assert left["status"] == "left out"
    assert seen_by(box, again) == set()


def test_a_letter_makes_nothing_private(box):
    read_document(box, "doc")
    extraction_run(box.conn, "doc", "shared")
    assert remembered(box, "doc", private=True)["space"] == "shared"


def test_an_extraction_remembers_at_most_30_facts(box, monkeypatch):
    from klepa_core.host import tools as tools_module

    monkeypatch.setattr(tools_module, "EXTRACT_FACTS", 2)
    read_document(box, "doc")
    extraction_run(box.conn, "doc", "shared")
    remembered(box, "doc", call="r1")
    remembered(box, "doc", call="r2")
    with pytest.raises(ToolRefused, match="extraction"):
        remembered(box, "doc", call="r3")
    assert tools_module.EXTRACT_FACTS == 2


def test_an_extraction_that_ended_may_do_nothing(box):
    read_document(box, "doc")
    extraction_run(box.conn, "doc", "shared", state="done")
    with pytest.raises(ToolRefused, match="over"):
        box.call("get", signed("get", {"id": "doc"}, "ext-1", "c1"))


def test_a_done_extraction_retires_the_records_older_facts(worker):
    from klepa_core.knowledge import Knowledge, RecordSource

    reader, conn, _clock, _, _, _, _ = worker
    reader.knowledge = Knowledge(conn, EventLog(conn))
    document(conn)
    old = conn.execute(
        "INSERT INTO extraction(evidence_id, text_hash, space_id, state, queued_at) VALUES ('d1', 'v0', 'shared', "
        "'done', 0)"
    ).lastrowid
    done = reader.knowledge.remember(
        person="owner",
        space="shared",
        statement="policy 4512",
        source=RecordSource("d1", 1, "policy 4512, valid until May"),
        quote="policy 4512",
        external=True,
    )
    conn.execute("INSERT INTO extraction_fact(extraction_id, fact_key) VALUES (?, ?)", (old, done.key))
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=True, kind=None)
    asyncio.run(reader.step())
    assert conn.execute("SELECT status FROM fact WHERE key = ?", (done.key,)).fetchone()[0] == "hidden"


def test_an_extraction_reads_nothing_into_the_owners_disclosures(box):
    """The final review's I1: what the extractor read is not the person's: their later facts stay shared."""
    read_document(box, "doc", private=True)
    extraction_run(box.conn, "doc", "personal:owner")
    box.call("get", signed("get", {"id": "doc"}, "ext-1", "c1"))
    assert box.conn.execute("SELECT COUNT(*) FROM disclosure_log").fetchone()[0] == 0


def test_no_extraction_starts_while_a_persons_file_is_still_being_read(worker):
    """The final review's I3: people first, also before their file's reading is queued."""
    from helpers import OWNER, job_of, record

    reader, conn, _clock, _, _, _, _ = worker
    document(conn)
    record(conn, "v1", chat_id=OWNER, message_id=50, kind="voice")
    job_of(conn, "v1", "voice", "running")
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]
    conn.execute("UPDATE job SET state = 'done' WHERE evidence_id = 'v1'")
    asyncio.run(reader.step())
    assert extractions(conn)[0] == ("d1", "running")


def test_a_file_whose_program_is_missing_holds_up_no_others_facts(worker):
    """#715: Homebrew moved the program, and the file's job waits for a start of Core that has it. One being read, or
    one of a kind Core reads, still goes first."""
    from helpers import OWNER, job_of, record

    reader, conn, _clock, _, _, _, queue = worker
    document(conn)
    record(conn, "v1", chat_id=OWNER, message_id=50, kind="voice")
    job_of(conn, "v1", "voice", "queued")
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]
    queue.readable = lambda: frozenset({"pdf", "image"})
    conn.execute("UPDATE job SET state = 'running' WHERE evidence_id = 'v1'")
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]
    conn.execute("UPDATE job SET state = 'queued' WHERE evidence_id = 'v1'")
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "running")]


def waiting_file(conn, at):
    """A person's file whose answer is still to come, sent at `at`."""
    conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (1, 'attachment', ?, 12, ?, 1, ?)",
        (OWNER, OWNER, at),
    )


@pytest.mark.parametrize("why", ["told lost", "a day old"])
def test_a_file_nobody_will_answer_holds_up_no_later_facts(worker, why):
    """It is never answered, so it counted as waiting for ever: no document's facts were found again. One is told lost;
    one whose turn died before the Mac slept for more than a day is not even that."""
    reader, conn, clock, _, _, _, _ = worker
    document(conn)
    waiting_file(conn, clock())
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]  # people first: its answer is still to come
    if why == "told lost":
        conn.execute("UPDATE host_message SET missed_at = ? WHERE kind = 'attachment'", (clock(),))
    else:
        clock.advance(86_401)
    asyncio.run(reader.step())
    assert extractions(conn)[0] == ("d1", "running")


def test_an_old_file_whose_turn_just_started_is_waited_for(worker):
    """After a pause of days: it was kept all along, and its answer is on its way now."""
    reader, conn, clock, _, _, _, _ = worker
    document(conn)
    waiting_file(conn, clock() - 2 * 86_400)
    conn.execute(
        "INSERT INTO host_update(update_id, host_message_id, issued_at) "
        "SELECT 1, id, ? FROM host_message WHERE kind = 'attachment'",
        (clock() - 60,),
    )
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "queued")]


def _extraction_run(conn, clock):
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES ('x', 'b', 1, 1, ?, ?, ?, ?)",
        (clock(), extraction_message(conn), clock(), clock() + 600),
    )


def _call(conn, clock, call):
    conn.execute("INSERT INTO host_tool_call(run_id, tool_call_id, tool, used_at) VALUES ('x', ?, 'remember', ?)",
                 (call, clock()))  # fmt: skip


def test_a_failed_extraction_is_not_tried_again_at_every_start(worker):
    """The final review's I5: only a new text version brings a failed extraction back."""
    reader, conn, _clock, _, _, _, _ = worker
    document(conn)
    for _ in range(3):
        asyncio.run(reader.step())
        reader.on_reply(extraction_message(conn), ok=False, kind="other")
        asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "failed")]
    reader.recover()
    assert extractions(conn) == [("d1", "failed")]


# ---- #419: the archive at its pace, and a busy provider pauses all background work ----------------------------------
def paced(worker, per_hour):
    from klepa_core.host.reader import Reader

    _, conn, clock, gate, resets, alerts, queue = worker
    paced = Reader(conn, queue, gate, resets, launched, EventLog(conn), alerts=alerts, album_quiet=60.0, clock=clock,
                   archive_per_hour=per_hour)  # fmt: skip
    return paced, conn, clock


def finish(reader, conn):
    message = conn.execute(
        "SELECT host_message_id FROM extraction WHERE state = 'running' UNION ALL "
        "SELECT host_message_id FROM reading WHERE state = 'running'"
    ).fetchone()[0]
    reader.on_reply(message, ok=True, kind=None)


def test_the_archive_is_read_at_its_pace(worker):
    reader, conn, clock = paced(worker, 2)
    for number in (1, 2, 3):
        document(conn, f"d{number}", message_id=40 + number)
    conn.execute("UPDATE evidence SET channel = 'vault'")  # the old Klepa's documents; a person's go at once
    asyncio.run(reader.step())
    finish(reader, conn)
    asyncio.run(reader.step())
    finish(reader, conn)
    asyncio.run(reader.step())
    assert [state for _, state in extractions(conn)] == ["done", "done", "queued"]
    clock.advance(3601)
    asyncio.run(reader.step())
    assert [state for _, state in extractions(conn)] == ["done", "done", "running"]


def test_a_persons_photo_is_read_whatever_the_archive_pace(worker):
    reader, conn, _clock = paced(worker, 1)
    document(conn)
    asyncio.run(reader.step())
    finish(reader, conn)
    asyncio.run(reader.step())
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}


def test_an_old_klepa_photo_waits_for_the_archive_pace(worker):
    reader, conn, _clock = paced(worker, 1)
    for name in ("v1", "v2"):
        photo(conn, name, "owner")
        conn.execute("UPDATE evidence SET channel = 'vault' WHERE id = ?", (name,))
        reader.queue_reading(name, 1)
    asyncio.run(reader.step())
    assert sorted(states(conn).values()) == ["queued", "running"]
    running = conn.execute("SELECT id, evidence_id FROM reading WHERE state = 'running'").fetchone()
    saved(conn, running["id"], running["evidence_id"])
    finish(reader, conn)
    asyncio.run(reader.step())
    assert sorted(states(conn).values()) == ["done", "queued"]


def test_a_busy_provider_pauses_all_background_work_longer_each_time(worker):
    """A usage limit lasts hours: each unit trying it in turn spent a call every few minutes all the while."""
    from klepa_core.host.reader import BUSY_PAUSE_SECONDS

    reader, conn, clock = worker[0], worker[1], worker[2]
    document(conn, "d1", message_id=41)
    document(conn, "d2", message_id=42)
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=False, kind="rate_limit")
    asyncio.run(reader.step())
    assert [state for _, state in extractions(conn)] == ["queued", "queued"]  # not the other one at once
    clock.advance(BUSY_PAUSE_SECONDS[0] + 1)
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=False, kind="rate_limit")
    asyncio.run(reader.step())
    clock.advance(BUSY_PAUSE_SECONDS[0] + 1)
    asyncio.run(reader.step())
    assert "running" not in [state for _, state in extractions(conn)]  # the second time, longer
    clock.advance(BUSY_PAUSE_SECONDS[1])
    asyncio.run(reader.step())
    finish(reader, conn)  # it works again
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=False, kind="rate_limit")
    asyncio.run(reader.step())
    clock.advance(BUSY_PAUSE_SECONDS[0] + 1)
    asyncio.run(reader.step())
    assert "running" in [state for _, state in extractions(conn)]  # the pause starts short again


def test_a_timeout_backs_its_unit_off_without_pausing_the_rest(worker):
    """Review of #430, I1: only a usage limit is the account's; a turn that timed out is its own unit's trouble."""
    reader, conn, _clock = worker[0], worker[1], worker[2]
    document(conn, "d1", message_id=41)
    document(conn, "d2", message_id=42)
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=False, kind="timeout")
    asyncio.run(reader.step())
    assert sorted(state for _, state in extractions(conn)) == ["queued", "running"]


def test_a_persons_answered_turn_ends_the_pause(worker):
    """Review of #430, I3: the provider answers a person again, so the background need not wait out its hour."""
    reader, conn, _clock = worker[0], worker[1], worker[2]
    document(conn, "d1", message_id=41)
    document(conn, "d2", message_id=42)
    asyncio.run(reader.step())
    reader.on_reply(extraction_message(conn), ok=False, kind="rate_limit")
    asyncio.run(reader.step())
    assert "running" not in [state for _, state in extractions(conn)]
    reader.on_person_ok()
    asyncio.run(reader.step())
    assert "running" in [state for _, state in extractions(conn)]


def test_a_persons_document_is_not_kept_behind_the_archive(worker):
    """Review of #430, I2: a contract sent the day after a move has its facts found, the old photos wait."""
    reader, conn, _clock = paced(worker, 12)
    photo(conn, "v1", "owner")
    conn.execute("UPDATE evidence SET channel = 'vault' WHERE id = 'v1'")
    reader.queue_reading("v1", 1)
    document(conn)
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "running")]
    assert states(conn) == {"v1#1": "queued"}


def test_the_old_klepas_notes_are_read_at_the_archives_pace(worker):
    """Re-review of #430, N1: a migrated note is the archive's, not a person's document."""
    reader, conn, _clock = paced(worker, 1)
    for number in (1, 2):
        document(conn, f"n{number}", message_id=40 + number)
    conn.execute("UPDATE evidence SET channel = 'core', tags = '[\"migrated\"]'")
    asyncio.run(reader.step())
    finish(reader, conn)
    asyncio.run(reader.step())
    assert [state for _, state in extractions(conn)] == ["done", "queued"]


def test_a_persons_documents_leave_the_archive_its_room(worker):
    """Re-review of #430, N2: only the archive's own turns count toward its pace."""
    reader, conn, _clock = paced(worker, 1)
    document(conn, "d1", message_id=41)
    asyncio.run(reader.step())
    finish(reader, conn)
    asyncio.run(reader.step())
    photo(conn, "v1", "owner")
    conn.execute("UPDATE evidence SET channel = 'vault' WHERE id = 'v1'")
    reader.queue_reading("v1", 1)
    asyncio.run(reader.step())
    assert states(conn) == {"v1#1": "running"}


# ---- #427: in channel mode a background turn ends on the job's reported end ---------------------------------------
def test_an_extraction_that_thinks_long_between_calls_is_not_cut_off(worker):
    """#427: the job's end is reported; tools quiet for minutes is a model thinking, not a turn that is over."""
    reader, conn, clock, _, _, _, _ = worker
    document(conn)
    asyncio.run(reader.step())
    _extraction_run(conn, clock)
    _call(conn, clock, "c1")
    clock.advance(180)
    reader.tick_running(180)
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "running")]


def test_an_extraction_with_no_end_by_its_time_is_queued_again_not_done(worker):
    """#427: a hung turn must not run retire_extracted as if it were done: it is tried again. Its end is always
    reported, so the time is only a backstop for a lost one (review of #448, I3): a turn still thinking past five
    minutes, its tools quiet 60 s, is not cut off and run twice at once."""
    from klepa_core.host.reader import JOB_SECONDS

    reader, conn, clock, _, _, _, _ = worker
    document(conn)
    asyncio.run(reader.step())
    first = extraction_message(conn)
    _extraction_run(conn, clock)
    _call(conn, clock, "c1")
    clock.advance(60)
    reader.tick_running(300)
    asyncio.run(reader.step())
    assert extraction_message(conn) == first  # still its own attempt
    reader.tick_running(JOB_SECONDS - 300)
    asyncio.run(reader.step())
    assert extractions(conn) == [("d1", "running")]  # not done: a new attempt, with a message of its own
    assert extraction_message(conn) != first
    assert conn.execute("SELECT uncounted FROM extraction").fetchone()[0] == 1


def test_a_reading_that_saved_and_fell_quiet_waits_for_its_end(worker):
    """Review of #448, I2: a long scan saved in parts, its model thinking between two saves: the reading's end is
    reported, so 20 s of quiet tools must not end it done with half its text."""

    reader, conn, clock, _, _, _, _ = worker
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    asyncio.run(reader.step())
    reading, message = conn.execute("SELECT id, host_message_id FROM reading").fetchone()
    saved(conn, reading, "p1")
    tool_call(conn, message, 5, clock)
    clock.advance(50)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "running"}
    reader.on_reply(message, True, None)
    asyncio.run(reader.step())
    assert states(conn) == {"p1#1": "done"}
