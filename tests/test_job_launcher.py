"""1b-4: in channel mode Core starts each background unit as a job of the gateway's agent RPC, on its own session."""

import asyncio
import json

import pytest

from helpers import OWNER, Clock, host_peers, reader_of, record
from klepa_core.events import EventLog
from klepa_core.host.gatewaycall import GatewayCallError
from klepa_core.host.jobs import JobLauncher
from klepa_core.host.queue import HostQueue
from klepa_core.host.turns import TurnRegistry, job_key


@pytest.fixture
def unit(core_db):
    cfg, conn, journal = core_db
    clock = Clock()
    queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(), clock=clock)
    turns = TurnRegistry(conn, queue, clock=clock)
    peer = reader_of("shared")
    record(conn, "rec-1", chat_id=OWNER, message_id=1)
    reading = conn.execute(
        "INSERT INTO reading(evidence_id, page, space_id, state, queued_at) VALUES ('rec-1', 1, 'shared', 'running', 0)"
    ).lastrowid
    message = queue.add_reading(reading, peer)
    return conn, queue, turns, message, peer


def launcher(unit, rpc, boot="boot-1"):
    conn, queue, turns, _, _ = unit
    return JobLauncher(turns, queue, rpc, lambda: boot, EventLog(conn))


def kinds(conn):
    return [row[0] for row in conn.execute("SELECT kind FROM event_log ORDER BY id")]


def test_a_launch_registers_the_job_and_calls_the_agent_rpc_on_its_own_session(unit):
    conn, queue, _, message, peer = unit
    calls = []

    async def rpc(params):
        calls.append(params)
        return {"runId": params["idempotencyKey"], "status": "accepted"}

    assert asyncio.run(launcher(unit, rpc)(message)) is True
    assert calls == [
        {
            "message": queue.background_text(message),
            "sessionKey": job_key(message),
            "deliver": False,  # a job's reply reaches nobody
            "timeout": 750,  # seconds: the gateway's own limit is two days
            "idempotencyKey": f"job-{message}",
        }
    ]
    run = conn.execute("SELECT boot_id, chat_id, sender_id, host_message_id FROM host_run").fetchone()
    assert tuple(run) == ("boot-1", peer, peer, message)
    assert kinds(conn) == ["job_launched"]


def test_a_launch_with_its_own_seconds(unit):
    calls = []

    async def rpc(params):
        calls.append(params["timeout"])

    assert asyncio.run(launcher(unit, rpc)(unit[3], 11)) is True
    assert calls == [11]


def test_a_launch_the_gateway_refused_ends_its_run_and_is_told_by_the_errors_kind_only(unit):
    conn, _, _, message, _ = unit

    async def rpc(params):
        raise RuntimeError(f"refused: {params['message']}")  # the error may carry the unit's text

    assert asyncio.run(launcher(unit, rpc)(message)) is False
    assert conn.execute("SELECT ended_at IS NOT NULL FROM host_run").fetchone()[0] == 1
    [(kind, data)] = conn.execute("SELECT kind, data FROM event_log").fetchall()
    assert (kind, data) == ("job_launch_failed", '{"error": "RuntimeError"}')


def test_a_launch_that_failed_at_the_gateway_is_told_with_its_code(unit):
    conn, _, _, message, _ = unit

    async def rpc(params):
        raise GatewayCallError("agent", "TIMEOUT", params["message"], sent=True)

    assert asyncio.run(launcher(unit, rpc)(message)) is False
    [(data,)] = conn.execute("SELECT data FROM event_log WHERE kind = 'job_launch_failed'").fetchall()
    assert json.loads(data) == {"error": "GatewayCallError", "code": "TIMEOUT"}


@pytest.mark.parametrize("case", ["no_boot", "no_text"])
def test_no_launch_without_a_gateway_boot_or_a_units_text(unit, case):
    conn, _, _, message, _ = unit
    calls = []

    async def rpc(params):
        calls.append(params)

    run = launcher(unit, rpc, boot=None if case == "no_boot" else "boot-1")
    assert asyncio.run(run(message if case == "no_boot" else message + 100)) is None
    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM host_run").fetchone()[0] == 0


def test_no_launch_of_an_empty_units_text(unit, monkeypatch):
    """Review M3: a digest whose row is gone has the empty text: nothing to start."""
    _conn, queue, _, message, _ = unit
    calls = []

    async def rpc(params):
        calls.append(params)

    monkeypatch.setattr(queue, "background_text", lambda host_message_id: "")
    assert asyncio.run(launcher(unit, rpc)(message)) is None
    assert calls == []


def test_a_reading_is_not_admitted_on_a_reminders_session(unit):
    """#440: each kind of job on its own session only."""
    _, _, turns, message, peer = unit
    turns.preregister(f"job-{message}", "boot-1", message)
    assert turns.job_person(f"job-{message}", job_key(message)) == (peer, peer)
    assert turns.job_person(f"job-{message}", turns.say_key(message)) is None
