"""Bills PR 2b: the morning's bill nudge in Klepa's words. A background turn of the person's reader writes it through
klepa__write_nudge, after the week summary; one chance, then Core's template (design R3.4, R4.5)."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from klepa_core.events import EventLog
from klepa_core.nudges import NudgeRefused, Nudges
from klepa_core.reminders import Reminders
from test_nudges import QUIET, ZONE, bill, row
from test_reader import box, worker  # noqa: F401  (fixtures)
from test_tools import NOW

TODAY = date(2027, 1, 15)


def make_nudges(core_db, clock):
    cfg, conn, _ = core_db
    members = {member.person_id: member for member in cfg.members}
    from klepa_core.gatekeeper.outbox import Outbox

    events = EventLog(conn)
    outbox = Outbox(conn, None, events, bot="family")
    reminders = Reminders(conn, outbox, cfg.locale, members, ZONE, QUIET, True, events, clock=clock)
    return Nudges(conn, outbox, cfg.locale, members, reminders, events, clock=clock)


def queued(nudges, person="owner"):
    scene = SimpleNamespace(conn=nudges.conn)
    item = bill(scene, "pay electricity", space="shared" if person == "owner" else f"personal:{person}")
    row(scene, item, "2026-12-28", label="December")
    row(scene, item, "2027-01-15", label="January")
    nudges.queue(TODAY.isoformat())
    nudge = nudges.conn.execute("SELECT id FROM bill_nudge WHERE person_id = ?", (person,)).fetchone()[0]
    line = nudges.conn.execute("SELECT id FROM bill_nudge_line WHERE nudge_id = ?", (nudge,)).fetchone()[0]
    return nudge, f"n{line}"


def nudge_states(conn):
    return [r[0] for r in conn.execute("SELECT state FROM bill_nudge ORDER BY id")]


# ---- the turn's text and its write ----------------------------------------------------------------------------------
@pytest.fixture
def nd(core_db):
    return make_nudges(core_db, lambda: NOW)


def test_the_turn_sees_each_line_by_id(nd):
    nudge, line = queued(nd)
    text = nd.turn_text(nudge)
    assert line in text
    assert "pay electricity" in text
    assert "December" in text
    assert "January" in text
    assert "klepa__write_nudge" in text
    assert "⟦" not in text


def test_a_written_nudge_holds_every_line(nd):
    nudge, line = queued(nd)
    with pytest.raises(NudgeRefused, match="the nudge is over"):
        nd.write(nudge, "Pay electricity", [line])
    nd.conn.execute("UPDATE bill_nudge SET state = 'running' WHERE id = ?", (nudge,))
    with pytest.raises(NudgeRefused, match=r"^ids: every listed id, each once, and no other$"):
        nd.write(nudge, "Pay electricity", [])
    with pytest.raises(NudgeRefused, match="at most 1000 characters"):
        nd.write(nudge, "x" * 1001, [line])
    nd.write(nudge, "Pay electricity", [line])
    assert nd.conn.execute("SELECT state, text FROM bill_nudge").fetchone()[:] == ("written", "Pay electricity")
    with pytest.raises(NudgeRefused, match="the nudge is written"):
        nd.write(nudge, "Again", [line])


# ---- the reader ------------------------------------------------------------------------------------------------------
@pytest.fixture
def nworker(worker, core_db):  # noqa: F811
    from test_week import make_week

    reader, clock = worker[0], worker[2]
    reader.week = make_week(core_db, clock=clock)
    reader.week.turns = True
    worker[6].week_text = reader.week.turn_text
    nudges = make_nudges(core_db, clock)
    reader.nudges = nudges
    worker[6].nudge_text = nudges.turn_text
    return worker


def test_a_queued_nudge_is_issued_after_the_week(nworker):
    from helpers import reader_of
    from test_week import week_row, week_states

    reader, conn = nworker[0], nworker[1]
    week_row(conn)
    _, line = queued(reader.nudges)
    asyncio.run(reader.step())
    assert week_states(conn) == ["running"]
    assert nudge_states(conn) == ["queued"]
    conn.execute("UPDATE week_summary SET state = 'written'")
    asyncio.run(reader.step())  # the week's turn is over
    asyncio.run(reader.step())
    assert nudge_states(conn) == ["running"]
    assert reader.current_kind(reader_of("personal:owner")) == "nudge"
    message = conn.execute("SELECT host_message_id FROM bill_nudge").fetchone()[0]
    served = nworker[6]._message(conn.execute("SELECT * FROM host_message WHERE id = ?", (message,)).fetchone())
    assert line in served["text"]


def test_a_nudge_without_a_reader_is_cancelled(nworker, monkeypatch):
    reader, conn = nworker[0], nworker[1]
    monkeypatch.setattr(reader.queue.peers, "reader_peers", lambda: {})
    queued(reader.nudges)
    asyncio.run(reader.step())
    assert nudge_states(conn) == ["cancelled"]
    assert reader.current is None


@pytest.mark.parametrize(("ok", "kind"), [(True, None), (False, "rate_limit")])
def test_a_nudge_turn_is_never_retried(nworker, ok, kind):
    reader, conn = nworker[0], nworker[1]
    queued(reader.nudges)
    asyncio.run(reader.step())
    message = conn.execute("SELECT host_message_id FROM bill_nudge").fetchone()[0]
    reader.on_reply(message, ok=ok, kind=kind)
    asyncio.run(reader.step())
    assert nudge_states(conn) == ["failed"]


def test_a_nudge_turn_past_its_time_fails(nworker):
    reader, conn = nworker[0], nworker[1]
    queued(reader.nudges)
    asyncio.run(reader.step())
    reader.tick_running(601)
    asyncio.run(reader.step())
    assert nudge_states(conn) == ["failed"]


def test_a_running_nudge_cut_by_a_restart_fails_to_its_template(nworker):
    reader, conn = nworker[0], nworker[1]
    queued(reader.nudges)
    asyncio.run(reader.step())
    reader.current = None
    reader.recover()
    assert nudge_states(conn) == ["failed"]


# ---- the tools -------------------------------------------------------------------------------------------------------
@pytest.fixture
def tbox(box, core_db):  # noqa: F811
    box.nudges = make_nudges(core_db, lambda: NOW)
    return box


def nudge_run(conn, nudges, run_id="nudge-1"):
    from helpers import reader_of

    peer = reader_of("personal:owner")
    nudge, line = queued(nudges)
    message = conn.execute(
        "INSERT INTO host_message(source_update_id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (NULL, 'reading', ?, (SELECT COALESCE(MAX(message_id), 0) + 1 FROM host_message), ?, 1, ?)",
        (peer, peer, NOW),
    ).lastrowid
    conn.execute("UPDATE bill_nudge SET host_message_id = ?, state = 'running' WHERE id = ?", (message, nudge))
    conn.execute(
        "INSERT INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, registered_at, "
        "expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
        (run_id, peer, peer, NOW, message, NOW, NOW + 600),
    )
    return line


def test_a_nudge_turn_writes_through_the_tool(tbox):
    from test_tools import signed

    line = nudge_run(tbox.conn, tbox.nudges)
    params = {"text": "Electricity today", "ids": [line]}
    assert tbox.call("write_nudge", signed("write_nudge", params, "nudge-1", "w1")) == {"status": "written"}


WRITE_WEEK = ("write_week", {"text": "x", "told": [], "left_out": []})


@pytest.mark.parametrize(("tool", "params"), [("get", {"id": "ev-1"}), ("week", {}), WRITE_WEEK])
def test_a_nudge_turn_may_only_write_its_nudge(tbox, tool, params):
    from klepa_core.host.tools import ToolRefused
    from test_tools import signed

    nudge_run(tbox.conn, tbox.nudges)
    with pytest.raises(ToolRefused, match="a nudge may only write the nudge"):
        tbox.call(tool, signed(tool, params, "nudge-1", "c1"))


def test_write_nudge_only_in_a_nudge_turn(tbox):
    from helpers import OWNER
    from klepa_core.host.tools import ToolRefused
    from test_tools import issue, signed

    line = nudge_run(tbox.conn, tbox.nudges)
    issue(tbox.conn, OWNER, "talk-1")
    with pytest.raises(ToolRefused, match="only a nudge writes it"):
        tbox.call("write_nudge", signed("write_nudge", {"text": "x", "ids": [line]}, "talk-1", "c1"))


def test_the_nudge_instruction():
    from klepa_core.host.instruction import MAX_CHARS, NUDGE_TOOLS, nudge_instruction

    assert NUDGE_TOOLS == ("klepa__write_nudge",)
    text = nudge_instruction("ru")
    assert "Russian" in text
    assert "klepa__write_nudge" in text
    assert text.isascii()
    assert len(text) <= MAX_CHARS
