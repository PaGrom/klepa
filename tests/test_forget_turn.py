"""The look through a member's notes for a forgotten thing (#627), as a background turn of the shared reader: who opens
it, where it stands among the reader's units, what its turn may do, and how it ends."""

import asyncio
from datetime import time
from zoneinfo import ZoneInfo

import pytest

from helpers import OWNER, reader_of
from klepa_core.events import EventLog
from klepa_core.forgetting import Forgetting, unsure
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.tools import ToolRefused
from klepa_core.knowledge import Knowledge, MessageSource, RecordSource
from test_reader import box, worker  # noqa: F401  (fixtures)
from test_tools import NOW, issue, signed

SHARED = reader_of("shared")


def masks(conn):
    for k, person in ((1, "owner"), (2, "member")):
        conn.execute("INSERT OR IGNORE INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, 0)", (person, k))


def note(host_dir, agent, text):
    path = host_dir / f"workspace-{agent}" / "MEMORY.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def ask(forgetting, item="words:tea", words="tea", space="shared"):
    forgetting.open(item, "owner", space, words=words)


def rows(conn):
    return [tuple(row) for row in conn.execute("SELECT agent, state FROM note_forget ORDER BY id")]


def looks(conn):
    return [row[0] for row in conn.execute("SELECT state FROM note_look ORDER BY id")]


# ---- the reader ------------------------------------------------------------------------------------------------------
@pytest.fixture
def fworker(worker, core_db, tmp_path):  # noqa: F811
    cfg, conn, _ = core_db
    masks(conn)
    reader, clock = worker[0], worker[2]
    outbox = Outbox(conn, None, EventLog(conn), bot="family")
    tell = unsure(
        outbox,
        "UNSURE",
        {member.person_id: member.telegram_id for member in cfg.members},
        (time(22), time(8)),
        ZoneInfo("Europe/Berlin"),
        clock=clock,
    )
    reader.forgetting = Forgetting(
        conn, tmp_path / "host", [m.person_id for m in cfg.members], unsure=tell, clock=clock
    )
    worker[6].forget_text = reader.forgetting.prompt
    return worker


def step(reader, times=1):
    for _ in range(times):
        asyncio.run(reader.step())


def reply(reader, ok=True, kind=None, *, named=()):
    """The turn of the running look: it names its lines, and ends."""
    current = reader.current
    if named is not None:
        reader.forgetting.name(current.reading_id, named)
    reader.on_reply(current.message_id, ok=ok, kind=kind)
    step(reader)


def test_a_look_is_a_turn_of_the_shared_reader(fworker, tmp_path):
    reader, conn = fworker[0], fworker[1]
    path = note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting)
    step(reader)
    assert (reader.current.kind, reader.current.peer) == ("forget", SHARED)
    assert reader.current_kind(SHARED) == "forget"
    message = conn.execute("SELECT * FROM host_message WHERE id = ?", (reader.current.message_id,)).fetchone()
    assert "*1: likes tea" in fworker[6]._message(message)["text"]
    reply(reader, named=[(1, 1, 1)])
    assert path.read_text() == ""
    assert rows(conn) == [("m1", "cleaned"), ("m2", "cleaned")]  # no note there: no turn
    assert reader.current is None
    step(reader)
    assert SHARED in fworker[4].calls  # its talk is made anew before the next unit


def test_a_look_waits_while_the_week_is_written_and_no_unit_runs_beside_it(fworker, core_db, tmp_path):
    from test_week import make_week, week_row, week_states

    reader, conn = fworker[0], fworker[1]
    reader.week = make_week(core_db, clock=fworker[2])
    reader.week.turns = True
    fworker[6].week_text = reader.week.turn_text
    note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting)
    week_row(conn)
    step(reader)
    assert (week_states(conn), looks(conn)) == (["running"], [])
    conn.execute("UPDATE week_summary SET state = 'written'")
    step(reader, 2)
    assert reader.current.kind == "forget"
    step(reader)
    assert looks(conn) == ["running"]


def test_a_photo_just_sent_is_read_before_the_look(fworker, tmp_path):
    from test_pictures import photo

    reader, conn = fworker[0], fworker[1]
    note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting)
    photo(conn, "p1", "owner")
    reader.queue_reading("p1", 1)
    step(reader)
    assert reader.current.kind == "reading"


def test_a_look_goes_before_the_old_klepas_photos(fworker, tmp_path):
    from test_pictures import photo

    reader, conn = fworker[0], fworker[1]
    note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting)
    photo(conn, "p1", "owner")
    conn.execute("UPDATE evidence SET channel = 'vault' WHERE id = 'p1'")
    reader.queue_reading("p1", 1)
    step(reader)
    assert reader.current.kind == "forget"


def test_a_turn_that_fails_after_its_call_counts(fworker, tmp_path):
    reader, conn = fworker[0], fworker[1]
    path = note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting, space="personal:owner")
    step(reader)
    reply(reader, ok=False, kind="other", named=[(1, 1, 1)])
    assert path.read_text() == ""
    assert rows(conn) == [("m1", "cleaned")]


def test_a_busy_provider_costs_no_try(fworker, tmp_path):
    reader, conn = fworker[0], fworker[1]
    note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting, space="personal:owner")
    step(reader)
    reply(reader, ok=False, kind="timeout", named=None)
    assert tuple(conn.execute("SELECT state, attempts FROM note_look").fetchone()) == ("queued", 0)
    step(reader)
    assert reader.current is None  # it waits its back-off


def test_a_look_that_never_answers_fails_and_the_asker_hears_it_once(fworker, tmp_path):
    reader, conn, clock = fworker[0], fworker[1], fworker[2]
    for agent in ("m1", "m2"):
        note(tmp_path / "host", agent, "likes tea\n")
    ask(reader.forgetting)
    for _ in range(6):  # three tries for each agent: a turn that ends without its call
        step(reader)
        assert reader.current.kind == "forget"
        reply(reader, named=None)
    assert rows(conn) == [("m1", "failed"), ("m2", "failed")]
    sent = conn.execute("SELECT chat_id, payload FROM outbound").fetchall()
    assert [row["chat_id"] for row in sent] == [OWNER]
    assert "UNSURE" in sent[0]["payload"]
    step(reader)
    assert reader.current is None
    clock.now += 86_401
    step(reader)
    assert reader.current.kind == "forget"  # and again the next night


@pytest.mark.parametrize("always", [False, True])
def test_a_look_the_gateway_refuses_waits_for_the_others_and_is_not_forgotten(fworker, tmp_path, always):
    """#338's order holds for a look too: a photo goes meanwhile, and then it is tried again, not a day later. One that
    is refused every time is given up, and the asker is told."""
    from test_pictures import photo

    reader, conn, clock = fworker[0], fworker[1], fworker[2]
    path = note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting, space="personal:owner")
    launched = []

    async def launch(message):
        kind = reader.current.kind
        launched.append(kind)
        if kind == "forget" and (always or launched.count("forget") == 1):
            return False
        if kind == "forget":
            reader.forgetting.name(reader.current.reading_id, [(1, 1, 1)])
        reader.on_reply(message, ok=True, kind=None)
        return True

    reader.launch = launch
    step(reader)
    assert looks(conn) == ["queued"]
    for minute in range(240):
        if minute % 20 == 1:
            photo(conn, f"p{minute}", "owner")
            reader.queue_reading(f"p{minute}", 1)
        clock.now += 60
        step(reader)
    assert "reading" in launched[1:3]
    assert rows(conn) == [("m1", "failed" if always else "cleaned")]
    assert (path.read_text() == "") is not always
    assert conn.execute("SELECT COUNT(*) FROM outbound").fetchone()[0] == int(always)


def test_a_look_past_its_time_is_tried_again(fworker, tmp_path):
    reader, conn = fworker[0], fworker[1]
    note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting, space="personal:owner")
    step(reader)
    reader.tick_running(100_000)
    step(reader)
    assert tuple(conn.execute("SELECT state, uncounted, attempts FROM note_look").fetchone()) == ("running", 1, 0)


def test_a_start_retires_the_running_look_and_begins_it_anew(fworker, tmp_path):
    reader, conn = fworker[0], fworker[1]
    note(tmp_path / "host", "m1", "likes tea\n")
    ask(reader.forgetting, space="personal:owner")
    step(reader)
    message = reader.current.message_id
    reader.current = None
    reader.recover()
    assert conn.execute("SELECT answered_at FROM host_message WHERE id = ?", (message,)).fetchone()[0] is not None
    assert (rows(conn), looks(conn)) == ([("m1", "waiting")], ["cancelled"])
    step(reader)
    assert looks(conn) == ["cancelled", "running"]


@pytest.mark.parametrize(("hour", "waits"), [(12, False), (2, True)])
def test_the_word_that_it_may_come_up_waits_out_quiet_hours(core_db, hour, waits):
    from datetime import datetime

    _, conn, _ = core_db
    zone = ZoneInfo("Europe/Berlin")
    now = datetime(2027, 1, 15, hour, tzinfo=zone).timestamp()
    outbox = Outbox(conn, None, EventLog(conn), bot="family")
    tell = unsure(outbox, "UNSURE", {"owner": OWNER}, (time(22), time(8)), zone, clock=lambda: now)
    tell("fact:1", "owner")
    tell("fact:1", "left-since")  # no chat any more: nobody to tell
    [row] = conn.execute("SELECT next_attempt_at FROM outbound").fetchall()
    assert (row[0] or 0) == (datetime(2027, 1, 15, 8, tzinfo=zone).timestamp() if waits else 0)


# ---- the tools -------------------------------------------------------------------------------------------------------
@pytest.fixture
def fbox(box, core_db, tmp_path):  # noqa: F811
    cfg, conn, _ = core_db
    masks(conn)
    box.knowledge = Knowledge(conn, EventLog(conn), clock=lambda: NOW)
    box.messages = object()  # there is a source of messages: nothing here reads it
    box.forgetting = box.knowledge.forgetting = Forgetting(
        conn, tmp_path / "host", [m.person_id for m in cfg.members], clock=lambda: NOW
    )
    return box


def look_run(box, tmp_path, run_id="forget-1"):  # noqa: F811
    note(tmp_path / "host", "m1", "likes tea\nmore\n")
    ask(box.forgetting, space="personal:owner")
    look = box.forgetting.next_look()
    message = box.conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, 1, ?, 1, ?)",
        (SHARED, SHARED, NOW),
    ).lastrowid
    box.conn.execute("UPDATE note_look SET host_message_id = ?, state = 'running' WHERE id = ?", (message, look))
    box.conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, SHARED, SHARED, NOW, message, NOW, NOW + 600),
    )
    return look


def drop(box, lines, run="forget-1", call="d1"):  # noqa: F811
    return box.call("drop_note_lines", signed("drop_note_lines", {"lines": lines}, run, call))


def test_a_look_names_its_lines_through_the_tool(fbox, tmp_path):
    look = look_run(fbox, tmp_path)
    assert drop(fbox, [[1, 1, 1]]) == {"status": "noted", "lines": 1}
    assert drop(fbox, [], call="d2") == {"status": "noted", "lines": 0}  # none is an answer too
    assert [row[0] for row in fbox.conn.execute("SELECT line FROM note_line")] == ["likes tea"]
    assert fbox.forgetting.named(look)


@pytest.mark.parametrize("lines", [[[9, 1, 1]], [[1, 0, 1]], [[1, 1]], [["1", 1, 1]], [1], [[1, True, 1]], "1:1"])
def test_a_line_that_is_not_there_or_no_line_at_all_is_refused(fbox, tmp_path, lines):
    look_run(fbox, tmp_path)
    with pytest.raises(ToolRefused):
        drop(fbox, lines)
    assert fbox.conn.execute("SELECT COUNT(*) FROM note_line").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("tool", "params"),
    [("get", {"id": "ev-1"}), ("recall", {}), ("forget", {"item": "fact:1"}), ("search", {"query": "x"}), ("week", {})],
)
def test_a_look_may_only_name_lines(fbox, tmp_path, tool, params):
    look_run(fbox, tmp_path)
    with pytest.raises(ToolRefused, match="may only name lines"):
        fbox.call(tool, signed(tool, params, "forget-1", "c1"))


def test_only_a_look_names_lines(fbox, tmp_path):
    look_run(fbox, tmp_path)
    issue(fbox.conn, OWNER, "run-1")
    with pytest.raises(ToolRefused, match="only a look"):
        drop(fbox, [[1, 1, 1]], run="run-1")


def test_a_look_that_ended_names_nothing(fbox, tmp_path):
    look = look_run(fbox, tmp_path)
    fbox.conn.execute("UPDATE note_look SET state = 'queued' WHERE id = ?", (look,))
    with pytest.raises(ToolRefused, match="over"):
        drop(fbox, [[1, 1, 1]])


def fact(box, *, space="shared", source=None):  # noqa: F811
    return box.knowledge.remember(
        person="owner",
        space=space,
        statement="the gate's code is 4711",
        source=source or MessageSource(OWNER, 7, "the gate's code is 4711"),
        quote="the gate's code is 4711",
        entity="the gate",
        entity_type="thing",
        external=isinstance(source, RecordSource),
    )


def open_items(conn):
    return {
        (row["item"], row["agent"], row["state"]) for row in conn.execute("SELECT item, agent, state FROM note_forget")
    }


def test_forgetting_a_fact_opens_its_looks_and_undo_closes_them(fbox):
    fact(fbox)
    [item] = fbox.knowledge.recall(["shared"], about="gate")
    issue(fbox.conn, OWNER, "run-1")
    done = fbox.call("forget", signed("forget", {"item": item["id"]}))
    assert (done["status"], done["item"]) == ("hidden", item["id"])
    assert "in the background" in done["note"]
    assert open_items(fbox.conn) == {(item["id"], "m1", "waiting"), (item["id"], "m2", "waiting")}
    assert "the gate's code is 4711" in fbox.forgetting.said({"item": item["id"], "words": None})[0]
    fbox.call("forget", signed("forget", {"item": item["id"], "undo": True}, call_id="call-2"))
    assert {state for _, _, state in open_items(fbox.conn)} == {"undone"}


def test_a_habit_and_a_personal_fact_concern_their_person_alone(fbox):
    fact(fbox, space="personal:owner")
    [item] = fbox.knowledge.recall(["personal:owner"], about="gate")
    habit = fbox.knowledge.learn_habit(
        person="owner", kind="tone", value="no jokes", quote="no jokes", source=MessageSource(OWNER, 8, "no jokes")
    )
    for each in (item["id"], f"habit:{habit}"):
        fbox.knowledge.forget(["shared", "personal:owner"], "owner", each)
    assert open_items(fbox.conn) == {(item["id"], "m1", "waiting"), (f"habit:{habit}", "m1", "waiting")}


def test_a_refused_forget_opens_nothing(fbox):
    issue(fbox.conn, OWNER, "run-1")
    with pytest.raises(ToolRefused, match="no such fact"):
        fbox.call("forget", signed("forget", {"item": "fact:nothing"}))
    assert open_items(fbox.conn) == set()


def test_a_fact_a_new_reading_did_not_find_again_opens_nothing(fbox):
    """Nobody asked for it to be forgotten: the record's new text just no longer says it."""
    fact(fbox, source=RecordSource("ev1", 1, "the gate's code is 4711"))
    key = fbox.conn.execute("SELECT key FROM fact").fetchone()[0]
    fbox.conn.execute("PRAGMA foreign_keys = OFF")
    fbox.conn.execute(
        "INSERT INTO extraction(id, evidence_id, text_hash, text_at, space_id, state, queued_at) "
        "VALUES (1, 'ev1', 'h', 0, 'shared', 'done', 0)"
    )
    fbox.conn.execute("INSERT INTO extraction_fact(extraction_id, fact_key, created) VALUES (1, ?, 1)", (key,))
    assert fbox.knowledge.retire_extracted("ev1", set(), 2) == 1
    assert open_items(fbox.conn) == set()


def test_the_forget_tool_says_that_it_does_not_erase(fbox):
    """In short in every prompt, for who asks days later; what to do with it, once something was forgotten."""
    assert "out of use, not erased" in fbox.tools["forget"].description
    fact(fbox)
    issue(fbox.conn, OWNER, "run-1")
    key = fbox.conn.execute("SELECT key FROM fact").fetchone()[0]
    note = fbox.call("forget", signed("forget", {"item": f"fact:{key}"}))["note"]
    assert "not erased" in note
    assert "do not bring that up" in note
