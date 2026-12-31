import asyncio
import contextlib
import re
import threading
import time
from types import SimpleNamespace

import pytest

from gatefakes import FakeChannel, FakeControl
from helpers import Clock, host_peers, wait_until
from klepa_core.app import _gate_of
from klepa_core.events import EventLog
from klepa_core.host import supervisor as module
from klepa_core.host.gatewaycall import GatewayCallError
from klepa_core.host.queue import HostQueue
from klepa_core.host.runtime import HostRuntimeError
from klepa_core.host.supervisor import Expectations, GatewayState, HostTiming, Supervisor, check_heartbeat

PEER = 2**51 + 7
FULL = {
    "registrations": [
        "before_dispatch",
        "before_prompt_build",
        "before_agent_run",
        "before_tool_call",
        "reply_payload_sending",
        "message_sending",
        "service",
    ],
    "plugin_sha256": "a" * 64,
    "policy": {"tools.profile": "minimal", "gateway.reload.mode": "off"},
    "model": "anthropic/claude-test",
    "runtime": "embedded",
}


class FakeAlerts:
    def __init__(self):
        self.raised = []

    def raise_(self, name, **fields):
        self.raised.append((name, fields))
        return True


@pytest.fixture
def make(core_db):
    cfg, conn, journal = core_db

    def build(*, mono=None, control=None, timing=None, on_hold=None, channel=None):
        queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers())
        alerts = FakeAlerts()
        supervisor = Supervisor(
            conn,
            queue,
            EventLog(conn),
            alerts=alerts,
            control=control or FakeControl(),
            timing=timing
            or HostTiming(
                first_heartbeat=1.0,
                probe=1.0,
                model_probe=1.0,
                tick=0.01,
                model_retries=(0.05, 0.05),
                probe_again=0.02,
                probe_fair=1.0,
            ),
            on_hold=on_hold,
            channel=channel or FakeChannel(),
            **({"mono": mono} if mono is not None else {}),
        )
        probes = AgentProbes()
        supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
        return supervisor, alerts, queue

    return build


def outlived():
    """A gateway that runs already: it outlived the last Core."""
    control = FakeControl()
    control.running = "process-0"
    return control


def managed(**changes):
    """Timings for Core's own gateway: its process is checked at every step."""
    timing = {"first_heartbeat": 1.0, "probe": 1.0, "probe_after_exit": 1.0, "model_probe": 1.0, "process_check": 0.01}
    timing["tick"] = 0.01
    timing["probe_fair"] = 1.0
    timing["model_retries"] = (0.05,)
    return HostTiming(**(timing | changes))


@contextlib.asynccontextmanager
async def running(supervisor):
    stop = asyncio.Event()
    task = asyncio.create_task(supervisor.run(stop))
    await asyncio.sleep(0.02)  # Core's start comes first: what a gateway said before it does not count (#840)
    try:
        yield
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)


async def model_answers(supervisor, ok=True, kind=None):
    """The gate's second probe: the model's turn replies, with an answer or with the kind of the model's error. Returns
    the probe it answered."""
    await wait_until(lambda: supervisor.model_probe_id is not None)
    probe = supervisor.model_probe_id
    supervisor.on_model_probe_reply(probe, ok, kind)
    return probe


async def gate(supervisor, boot="boot-aaaaaaaa"):
    """Pass the start gate the way the host and the adapter would: a full heartbeat, then whatever probe is current
    answered: the hook probe's turn and the block the host writes to its chat, the model probe's answer. A gate that
    began on an earlier boot's heartbeat starts again for this one, and its probes get answered too."""

    def answered():
        if supervisor.gated_boot != boot:
            supervisor.on_heartbeat(boot, FULL)  # again and again, as the plugin does
        if supervisor.probe_id is not None:
            supervisor.on_probe_turn(supervisor.probe_id)
            supervisor.on_probe_blocked()
        if supervisor.model_probe_id is not None:
            supervisor.on_model_probe_reply(supervisor.model_probe_id, True, None)
        return supervisor.state is GatewayState.RUNNING and supervisor.gated_boot == boot

    await wait_until(answered)


def test_a_full_heartbeat_has_no_problems():
    assert check_heartbeat(FULL, Expectations(plugin_sha256="a" * 64, policy={"tools.profile": "minimal"})) == []


@pytest.mark.parametrize(
    ("change", "expect", "problem"),
    [
        ({"registrations": ["before_dispatch"]}, Expectations(), "hook:before_agent_run"),
        ({"registrations": "all"}, Expectations(), "registrations"),
        ({"plugin_sha256": "xyz"}, Expectations(), "plugin_sha256"),
        ({}, Expectations(plugin_sha256="b" * 64), "plugin_sha256"),
        (
            {"policy": {"tools.profile": "full"}},
            Expectations(policy={"tools.profile": "minimal"}),
            "policy:tools.profile",
        ),
        ({"policy": {"x": 1}}, Expectations(policy={"x": True}), "policy:x"),
        ({"policy": {}}, Expectations(policy={"x": None}), "policy:x"),
        ({"policy": []}, Expectations(), "policy"),
        ({"model": "claude-cli/opus"}, Expectations(), "model"),
        ({"model": "openai/gpt-5.6-terra"}, Expectations(model="anthropic/claude-sonnet-5"), "model"),
        ({"model": "openai-codex/gpt-5.6-terra"}, Expectations(), "model"),
        ({"model": "codex/gpt"}, Expectations(), "model"),
        ({"model": ""}, Expectations(), "model"),
        ({"runtime": None}, Expectations(), "runtime"),
        ({"runtime": "acp"}, Expectations(runtime="embedded"), "runtime"),
    ],
)
def test_heartbeat_problems_are_named(change, expect, problem):
    assert problem in check_heartbeat(FULL | change, expect)


def test_the_configured_chatgpt_model_is_no_problem():
    # A ChatGPT model on OpenClaw's own runtime stays under the egress proxy (installer design, section 2).
    expect = Expectations(model="openai/gpt-5.6-terra")
    assert check_heartbeat(FULL | {"model": "openai/gpt-5.6-terra"}, expect) == []


def test_another_openclaw_release_is_a_problem():
    expect = Expectations(version="2026.10.33")
    assert check_heartbeat(FULL | {"version": "2026.10.33"}, expect) == []
    assert check_heartbeat(FULL | {"version": "2027.1.0"}, expect) == ["version"]
    assert check_heartbeat(FULL, expect) == ["version"]


async def test_the_start_gate_runs_the_live_probe(make):
    supervisor, alerts, _ = make()
    assert supervisor.state is GatewayState.STARTING
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_id is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await model_answers(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert supervisor.gated_boot == "boot-aaaaaaaa"
    assert alerts.raised == []
    assert (supervisor.probe_id, supervisor.probe_key) == (None, None)  # the probe ended


async def test_no_heartbeat_stops_with_an_alert(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=HostTiming(first_heartbeat=0.2, tick=0.01))
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "no_heartbeat"
    assert alerts.raised == [("host_failed", {"reason": "no_heartbeat"})]
    assert control.stops == 1


async def test_a_heartbeat_with_problems_fails_the_gate_by_name(make):
    supervisor, _, _ = make(timing=HostTiming(first_heartbeat=0.2, tick=0.01))
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL | {"registrations": ["before_dispatch", "before_agent_run"]})
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "heartbeat:hook:before_prompt_build"


async def test_a_failed_probe_stops_that_boot_and_a_new_boot_tries_again(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=HostTiming(first_heartbeat=1.0, probe=0.2, tick=0.01))
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        assert supervisor.reason == "probe"
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        assert supervisor.state is GatewayState.STOPPED
        supervisor.on_heartbeat("boot-bbbbbbbb", FULL)
        assert supervisor.state is GatewayState.STARTING
    assert control.stops >= 1


async def test_the_probe_needs_the_turn_and_then_the_hosts_block_message(make):
    supervisor, _, _ = make(timing=HostTiming(first_heartbeat=1.0, probe=0.3, tick=0.01))
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_id is not None)
        supervisor.on_probe_blocked()  # a block message before the turn proves nothing
        supervisor.on_probe_turn(supervisor.probe_id)  # the turn, but the host never wrote the block
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "probe"


async def test_a_gateway_that_is_not_ready_fails_the_gate(make):
    supervisor, _, _ = make(control=FakeControl(ready="readyz"))
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "readyz"


async def test_silence_holds_and_the_same_boot_brings_running_back(make):
    mono = Clock(1000.0)
    supervisor, alerts, _ = make(mono=mono)
    async with running(supervisor):
        await gate(supervisor)
        mono.advance(16)
        assert not supervisor.may_release()  # sends wait at once (spec 4.2)
        assert supervisor.state is GatewayState.RUNNING  # a short pause is no alarm
        mono.advance(165)
        await wait_until(lambda: supervisor.state is GatewayState.HOLD)
        assert (supervisor.reason, alerts.raised) == ("silent", [("host_silent", {})])
        assert supervisor.turns_blocked()
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        assert supervisor.state is GatewayState.RUNNING
        assert supervisor.may_release()


async def test_a_new_boot_passes_the_gate_again_without_alerts(make):
    supervisor, alerts, _ = make()
    async with running(supervisor):
        await gate(supervisor)
        supervisor.on_heartbeat("boot-bbbbbbbb", FULL)  # the gateway restarted (scenario 41)
        assert supervisor.state is GatewayState.STARTING
        assert not supervisor.may_release()  # a boot that has not passed the gate sends nothing yet
        await wait_until(lambda: supervisor.probe_id is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await model_answers(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert supervisor.gated_boot == "boot-bbbbbbbb"
    assert supervisor.may_release()
    assert alerts.raised == []


async def test_a_bad_heartbeat_while_running_stops_the_gateway(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control)
    async with running(supervisor):
        await gate(supervisor)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL | {"model": "claude-cli/opus"})
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "heartbeat:model"
    assert ("host_failed", {"reason": "heartbeat:model"}) in alerts.raised
    assert control.stops == 1


async def test_pause_holds_until_resume_even_across_restarts(make):
    supervisor, _, _ = make()
    async with running(supervisor):
        await gate(supervisor)
        supervisor.pause()
        assert (supervisor.state, supervisor.reason) == (GatewayState.HOLD, "paused")
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        assert supervisor.state is GatewayState.HOLD
    again, _, _ = make()
    assert (again.state, again.paused, again.describe()) == (GatewayState.HOLD, True, "host_paused")
    again.resume()
    assert (again.state, again.paused) == (GatewayState.STARTING, False)


async def test_people_get_the_hold_reply_while_the_host_is_on_hold(make):
    calls = []
    supervisor, _, _ = make(on_hold=lambda: calls.append(1), timing=HostTiming(first_heartbeat=0.1, tick=0.01))
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await wait_until(lambda: len(calls) >= 2)


def test_describe_names_a_service_text(make):
    supervisor, _, _ = make()
    assert supervisor.describe() == "host_starting"
    supervisor.state = GatewayState.HOLD
    assert supervisor.describe() == "host_hold"


async def test_core_starts_its_own_gateway_and_a_failed_start_stops_it(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        await gate(supervisor)
    assert supervisor.gated_process == "process-1"
    broken = FakeControl(start="config: not installed")
    supervisor, alerts, _ = make(control=broken, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_failed", {"reason": "start: config: not installed"})]


async def test_a_start_that_raises_is_a_failed_start_the_owner_hears_of(make):
    """A full disk or a folder with the wrong mode inside the start: STOPPED with an alert, never a loop that dies
    and leaves the host STARTING in silence."""
    control = FakeControl(start=OSError(28, "No space left on device"))
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_failed", {"reason": "start: OSError"})]
    assert control.stops == 1


async def test_a_readiness_check_that_raises_fails_the_gate(make):
    control = FakeControl(PermissionError(13, "Permission denied"))
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_failed", {"reason": "ready: PermissionError"})]


async def test_a_gateway_that_exits_is_started_again_and_gated_again(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        control.running = None  # a clean exit: launchd leaves it down
        await wait_until(lambda: control.starts == 2)
        assert supervisor.state is GatewayState.STARTING
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert ("host_exited", {}) in alerts.raised
    assert supervisor.gated_process == "process-2"


async def test_a_new_gateway_process_is_gated_before_its_first_heartbeat(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        control.running = "process-crashed-and-restarted"  # launchd brought it back within a second
        await wait_until(lambda: supervisor.state is GatewayState.STARTING)
        assert supervisor.reason == "new_process"
    assert alerts.raised == []


async def test_a_gateway_core_stopped_stays_down_until_resume(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed(first_heartbeat=0.2))
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.1)
        assert (control.starts, control.stops) == (1, 1)  # stopped for good: no restart, no host_exited
        supervisor.resume()
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor)
    assert [name for name, _ in alerts.raised] == ["host_failed"]


async def test_the_last_beat_of_a_gateway_being_stopped_is_no_new_start(make):
    """#840: it was slow, and its first heartbeat came while Core was stopping it. The gate then waited for a gateway
    that was gone, and failed once more a minute later."""
    control = FakeControl()
    stopping, go_on = asyncio.Event(), asyncio.Event()
    stop = control.stop

    async def slow_stop():
        stopping.set()
        await go_on.wait()
        await stop()

    control.stop = slow_stop
    supervisor, alerts, _ = make(control=control, timing=managed(first_heartbeat=0.2))
    async with running(supervisor):
        await asyncio.wait_for(stopping.wait(), 5)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        go_on.set()
        await asyncio.sleep(0.1)
        assert (supervisor.state, supervisor.reason) == (GatewayState.STOPPED, "no_heartbeat")
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)  # once more: the stop gives up before a slow process is gone
        await asyncio.sleep(0.1)
        assert (supervisor.state, supervisor.reason) == (GatewayState.STOPPED, "no_heartbeat")
    assert [name for name, _ in alerts.raised] == ["host_failed"]


async def test_the_gateway_before_the_start_names_no_problem_of_the_new_one(make):
    """#840: the old version's gateway beat until Core replaced it, and the owner read that the new one's plugin was
    wrong. It had only said nothing yet."""
    control = outlived()
    supervisor, _, _ = make(control=control, timing=managed(first_heartbeat=0.2))
    supervisor.expect = Expectations(plugin_sha256="b" * 64)
    supervisor.on_heartbeat("boot-old-old", FULL)
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "no_heartbeat"


async def test_a_gateway_that_exits_while_paused_comes_back_paused(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        supervisor.pause()
        control.running = None
        await wait_until(lambda: control.starts == 2)
        await asyncio.sleep(0.05)
        assert supervisor.state is GatewayState.HOLD
    supervisor.resume()
    assert supervisor.state is GatewayState.STARTING


async def test_an_unreadable_launchd_answer_never_restarts_the_gateway(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        control.running = "unknown"
        await asyncio.sleep(0.1)
        assert supervisor.state is GatewayState.RUNNING
    assert (control.starts, alerts.raised) == (1, [])


async def test_an_unreadable_process_after_the_probe_passes_the_gate_and_gates_the_next_answer(make):
    """The probe proved the hooks; only the process could not be read. The gate passes, and the next readable answer
    is a process the gate has not seen, so it runs once more."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_id is not None)
        control.running = "unknown"
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await model_answers(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
        assert supervisor.gated_process is None
        control.running = "process-1"
        await wait_until(lambda: supervisor.reason == "new_process")
        await gate(supervisor)
    assert supervisor.gated_process == "process-1"
    assert (control.starts, control.stops, alerts.raised) == (1, 0, [])


async def test_a_gateway_that_keeps_exiting_is_stopped(make):
    """Each time it passes the gate and then exits by itself; the third time in ten minutes Core stops it."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        for boot in ("boot-aaaaaaaa", "boot-bbbbbbbb", "boot-cccccccc"):
            await gate(supervisor, boot=boot)
            control.running = None  # a clean exit: launchd leaves it down
            await wait_until(lambda: control.running is not None or supervisor.state is GatewayState.STOPPED)
    assert supervisor.state is GatewayState.STOPPED
    assert supervisor.reason == "exited_repeatedly"
    assert [name for name, _ in alerts.raised] == ["host_exited", "host_exited", "host_crashing"]
    assert (control.starts, control.stops) == (3, 1)


async def hook_probe_passes(supervisor, boot="boot-aaaaaaaa"):
    supervisor.on_heartbeat(boot, FULL)
    await wait_until(lambda: supervisor.probe_id is not None)
    supervisor.on_probe_turn(supervisor.probe_id)
    supervisor.on_probe_blocked()
    await wait_until(lambda: supervisor.model_probe_id is not None)


async def test_the_gate_asks_the_model_once_and_runs_only_on_its_answer(make):
    supervisor, alerts, _ = make()
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        assert supervisor.state is GatewayState.STARTING
        supervisor.on_model_probe_reply(supervisor.model_probe_id, True, None)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert alerts.raised == []
    assert (supervisor.probe_key, supervisor.model_probe_key) == (None, None)  # both probes ended


async def test_a_token_the_model_refuses_stops_the_gateway_at_once(make):
    """A token that stopped working is found at the gate, before a person's question meets it; asking again does not
    help, a new token does."""
    supervisor, alerts, _ = make()
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        first = await model_answers(supervisor, ok=False, kind="auth")
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "model_auth"
    assert alerts.raised == [("host_model_auth", {"reason": "model_auth"})]
    assert first is not None
    assert supervisor.model_probe_id is None  # asked once: no second probe for a refused token


async def test_a_busy_model_is_asked_again_and_a_later_answer_passes_quietly(make):
    """The provider's 429 or 529 after a night's restart: the gate asks again after a pause."""
    supervisor, alerts, _ = make()
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        first = await model_answers(supervisor, ok=False, kind="rate_limit")
        await wait_until(lambda: supervisor.model_probe_id not in (None, first))
        await model_answers(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert alerts.raised == []


async def test_a_model_that_keeps_erring_lets_the_host_run_with_an_alert(make):
    """People then get Core's apology for each message until the provider answers again, never a host that waits
    for the owner's Resume."""
    supervisor, alerts, _ = make()
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        asked = set()
        while supervisor.state is GatewayState.STARTING:
            if supervisor.model_probe_id is not None and supervisor.model_probe_id not in asked:
                asked.add(supervisor.model_probe_id)
                supervisor.on_model_probe_reply(supervisor.model_probe_id, False, "provider")
            await asyncio.sleep(0.01)
    assert supervisor.state is GatewayState.RUNNING
    assert len(asked) == 3
    assert alerts.raised == [("host_model_unavailable", {"reason": "provider"})]


async def test_a_model_that_never_answers_stops_the_gateway(make):
    """No reply to any of its probes: a person would meet silence, so the host stops and people get the hold text."""
    timing = HostTiming(first_heartbeat=1.0, probe=1.0, model_probe=0.2, tick=0.01, model_retries=(0.05, 0.05))
    supervisor, alerts, _ = make(timing=timing)
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "model_silent"
    assert alerts.raised == [("host_failed", {"reason": "model_silent"})]


async def test_a_reply_to_another_model_probe_changes_nothing(make):
    """A reply of an earlier probe, delivered late, never decides the current one."""
    supervisor, alerts, _ = make()
    supervisor.on_model_probe_reply(1, False, "auth")  # no model probe is waiting: an earlier boot's
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        current = supervisor.model_probe_id
        supervisor.on_model_probe_reply(current - 1, False, "auth")
        supervisor.on_model_probe_reply(current + 1, True, None)
        await asyncio.sleep(0.1)
        assert supervisor.state is GatewayState.STARTING
        supervisor.on_model_probe_reply(current, True, None)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert alerts.raised == []


async def test_the_model_has_a_longer_budget_than_the_hooks(make):
    """OpenClaw itself retries a busy provider for about 80 s within one turn, so the model probe waits longer than
    the hooks' probe: a slow answer passes the gate instead of counting as silence."""
    timing = HostTiming(first_heartbeat=1.0, probe=0.2, model_probe=2.0, tick=0.01, model_retries=())
    supervisor, alerts, _ = make(timing=timing)
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        probe = supervisor.model_probe_id
        await asyncio.sleep(0.5)  # longer than the hooks' probe may take
        supervisor.on_model_probe_reply(probe, True, None)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert alerts.raised == []


def test_the_default_budget_outlasts_openclaws_own_retries():
    timing = HostTiming()
    assert timing.model_probe >= 120.0  # OpenClaw gave up on a busy provider after 82 s (finding 17)
    assert timing.model_retries == (30.0,)


async def test_a_gateway_the_owners_login_stopped_comes_back_without_an_alert(make):
    """OpenClaw 2026.10 stores a token only while no gateway runs, so host login stops it: Core waits while login
    holds its lock, then starts the gateway again and gates it, and tells the owner nothing he did not do himself."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        control.login = "busy"
        control.running = None
        await wait_until(lambda: (supervisor.state, supervisor.reason) == (GatewayState.STARTING, "login"))
        await asyncio.sleep(0.3)
        assert control.starts == 1  # not while login holds OpenClaw's state
        control.login = "stopped"
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert alerts.raised == []


async def test_the_gateway_starts_as_soon_as_a_login_is_done_not_after_the_time_of_a_start(make):
    """Core sees the gateway gone while login still holds the state, so it starts nothing. It then waited for the first
    heartbeat of a gateway nobody had started, a minute without Klepa, before it looked at the login again."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed(first_heartbeat=60.0))
    async with running(supervisor):
        await gate(supervisor)
        control.answer = "startupz"  # a gateway that is gone answers nothing, however fresh its last heartbeat is
        control.login = "busy"
        control.running = None
        await wait_until(lambda: (supervisor.state, supervisor.reason) == (GatewayState.STARTING, "login"))
        await asyncio.sleep(0.3)  # the gate waits now
        assert control.starts == 1
        control.login = "stopped"
        await wait_until(lambda: control.starts == 2, timeout=3.0)
        control.answer = None
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert alerts.raised == []


async def test_a_long_login_is_no_slow_start(make):
    """A sign-in by a device code takes the owner minutes: the time of a start counts from its end."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed(first_heartbeat=0.4, slow_start=0.2))
    async with running(supervisor):
        await gate(supervisor)
        control.answer = "startupz"
        control.login = "busy"
        control.running = None
        await wait_until(lambda: (supervisor.state, supervisor.reason) == (GatewayState.STARTING, "login"))
        await asyncio.sleep(1.0)
        assert (control.starts, supervisor.state) == (1, GatewayState.STARTING)
        assert alerts.raised == []


async def test_a_login_during_the_start_gate_restarts_quietly(make):
    """The gate fails because login stopped the gateway under it: that is no failure of the gateway."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed(first_heartbeat=0.3))
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        control.login = "stopped"
        control.running = None
        await wait_until(lambda: control.starts == 2)
        assert supervisor.state is not GatewayState.STOPPED
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert alerts.raised == []


def test_the_probe_waits_longer_only_for_a_gateway_that_replaces_a_dead_one():
    """A gateway that replaces a killed one holds the probe chat while the dead process's lease runs out (OpenClaw
    2026.10, about a minute); a first start has no lease to wait for, and a refused hook should stop it sooner."""
    timing = HostTiming()
    assert timing.probe == 60.0
    assert timing.probe_after_exit >= 120.0
    for reason in ("exited", "new_process", "new_boot", "login"):
        assert timing.probe_budget(reason) == timing.probe_after_exit
    for reason in (None, "start", "resume"):
        assert timing.probe_budget(reason) == timing.probe


def test_a_rejected_version_names_what_was_found_and_what_was_wanted(make, core_db):
    """The final review of 1c-2's deferred minor: heartbeat:version said that the version differs, not which."""
    import json

    _, conn, _ = core_db
    supervisor, _, _ = make()
    supervisor.expect = Expectations(version="2026.10.33")
    supervisor.on_heartbeat("boot-aaaaaaaa", FULL | {"version": "2026.9.4"})
    row = conn.execute("SELECT data FROM event_log WHERE kind='heartbeat_rejected'").fetchone()
    data = json.loads(row[0])
    assert (data["version"], data["wanted_version"]) == ("2026.9.4", "2026.10.33")


# ---- a slow start, and an upgrade (#840) ----------------------------------------------------------------------------
def slow(**changes):
    return managed(**({"first_heartbeat": 0.2, "start_most": 5.0, "slow_start": 5.0} | changes))


async def test_a_gateway_still_coming_up_is_waited_for(make):
    control = FakeControl()
    control.up = False
    supervisor, alerts, _ = make(control=control, timing=slow())
    async with running(supervisor):
        await asyncio.sleep(0.6)  # three times what a gateway that is up gets for its first heartbeat
        assert supervisor.state is GatewayState.STARTING
        control.up = True
        await gate(supervisor)
    assert (alerts.raised, control.stops) == ([], 0)


async def test_one_that_beats_before_it_has_started_is_waited_for_too(make):
    control = FakeControl(ready="startupz")
    control.up = False
    supervisor, alerts, _ = make(control=control, timing=slow())
    async with running(supervisor):
        for _ in range(6):
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await asyncio.sleep(0.1)
        assert supervisor.state is GatewayState.STARTING
        control.answer, control.up = None, True
        await gate(supervisor)
    assert (alerts.raised, control.stops) == ([], 0)


@pytest.mark.parametrize("beats", [False, True])
async def test_one_that_never_starts_fails_when_its_time_is_over(make, beats):
    control = FakeControl(ready="startupz")
    control.up = False
    supervisor, alerts, _ = make(control=control, timing=slow(start_most=0.6))
    began = time.monotonic()
    async with running(supervisor):
        if beats:
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert time.monotonic() - began >= 0.6
    assert alerts.raised == [("host_failed", {"reason": "startupz" if beats else "no_heartbeat"})]


async def test_one_that_has_started_and_says_nothing_gets_no_more_than_the_first_heartbeats_time(make):
    control = FakeControl()
    control.up = False
    supervisor, _, _ = make(control=control, timing=slow())
    async with running(supervisor):
        await asyncio.sleep(0.4)
        control.up = True
        up = time.monotonic()
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert 0.1 < time.monotonic() - up < 1.0
    assert supervisor.reason == "no_heartbeat"


async def test_one_that_answers_slowly_once_it_has_started_begins_no_new_wait(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=slow())
    async with running(supervisor):
        await asyncio.sleep(0.05)
        control.up = False
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=2)


@pytest.mark.parametrize("now", ["process-crashed-and-restarted", None])
async def test_another_process_or_none_ends_the_wait(make, now):
    control = FakeControl()
    control.up = False
    supervisor, _, _ = make(control=control, timing=slow())
    async with running(supervisor):
        await asyncio.sleep(0.05)
        control.running = now
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=2)


async def test_an_answer_of_launchd_that_cannot_be_read_does_not_end_the_wait(make):
    control = FakeControl()
    control.up = False
    supervisor, _, _ = make(control=control, timing=slow())
    async with running(supervisor):
        await asyncio.sleep(0.05)
        process, control.running = control.running, "unknown"
        await asyncio.sleep(0.5)
        assert supervisor.state is GatewayState.STARTING
        control.running, control.up = process, True
        await gate(supervisor)


async def test_a_heartbeat_that_comes_during_the_last_look_counts(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=slow(process_check=0.15))
    looks = []

    async def process():
        looks.append(True)
        if len(looks) > 1 and supervisor.boot_id is None:
            await asyncio.sleep(0.2)  # past the limit
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        return control.running

    control.process = process
    async with running(supervisor):
        await wait_until(lambda: supervisor.probe_id is not None)
    assert alerts.raised == []


def crashing_while_it_comes_up(control, mono, takes, supervisor):
    """Each boot beats, and dies `takes` seconds after the last one, before it has started. By the test's own clock:
    how fast the machine is that runs the test changes nothing."""
    control.up = False
    boots = iter(range(1000))

    async def ready(within=None):
        mono.advance(takes)
        number = next(boots)
        control.running = f"process-crashed-{number}"
        supervisor.on_heartbeat(f"boot-again-{number}", FULL)
        return "startupz"

    control.ready = ready


# a quick Mac sees the third crash, a busy one the end of the start's time, after two of them or after one
@pytest.mark.parametrize("takes", [1.0, 40.0, 100.0])
async def test_a_gateway_that_crashes_while_it_comes_up_is_one_trouble_however_busy_the_mac(make, takes):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed(first_heartbeat=60.0, start_most=300.0))
    crashing_while_it_comes_up(control, mono, takes, supervisor)
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        assert supervisor.reason == module.CRASHES
        assert supervisor.last_failure == (module.CRASHES if takes == 1.0 else "startupz")  # for the log
        for number in range(2, 5):  # repair, three times
            mono.advance(HostTiming().repair_delay + 1)
            await wait_until(lambda n=number: control.starts == n)
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        mono.advance(HostTiming().repair_delay + 1)
        await wait_until(lambda: len(alerts.raised) == 2)
    assert alerts.raised == [("host_crashing", {}), ("host_crashes_go_on", {})]


async def test_after_crashes_a_check_that_fails_otherwise_is_the_same_trouble(make):
    """They read "I am mending it, nothing for you to do": no second text says otherwise until repair gives up."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:2]:
            await crash(supervisor, control, boot, "running")
        supervisor.on_heartbeat(BOOTS[2], FULL)
        await wait_until(lambda: supervisor.probe_id is not None)
        mono.advance(HostTiming().probe_after_exit)  # and nobody answers this one's probe
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        assert (supervisor.reason, supervisor.last_failure) == (module.CRASHES, "probe")
    assert alerts.raised == [("host_crashing", {})]


async def test_a_token_the_model_refuses_is_told_after_crashes_too(make):
    """Only the owner cures that one."""
    supervisor, alerts, _ = make(timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        supervisor._tell_crashes()
        supervisor._in_a_row = 2
        supervisor._set(GatewayState.STARTING, "new_boot")
        await supervisor._fail("model_auth", alert="host_model_auth")
        assert supervisor.reason == "model_auth"
    assert alerts.raised == [("host_crashing", {}), ("host_model_auth", {"reason": "model_auth"})]


async def test_a_start_that_cannot_be_made_is_told_after_crashes_too(make):
    """Its reason names the cure: a full disk, a program that is not there."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot, "running")
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)

        async def start():
            return "config: No space left on device"

        control.start = start
        mono.advance(HostTiming().repair_delay + 1)
        await wait_until(lambda: len(alerts.raised) == 2)
    assert alerts.raised[1] == ("host_failed", {"reason": "start: config: No space left on device"})


async def test_a_gateway_that_is_not_the_right_one_is_told_after_crashes_too(make):
    supervisor, alerts, _ = make(timing=managed())
    supervisor._tell_crashes()
    supervisor._in_a_row = 2
    await supervisor._fail("heartbeat:version")
    assert alerts.raised[1:] == [("host_failed", {"reason": "heartbeat:version"})]


async def test_one_that_works_and_then_fails_otherwise_is_told(make):
    """It crashed, was mended and runs: what stops it now is news."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:2]:
            await crash(supervisor, control, boot, "running")
        await gate(supervisor, boot=BOOTS[2])
        supervisor._stop_reason = "channel_start"
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_crashing", {}), ("host_failed", {"reason": "channel_start"})]


async def test_crashes_during_the_repair_of_another_failure_have_one_all_clear(make):
    """Not "I restarted it and it works again" at once, and that it is over an hour later."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        supervisor._stop_reason = "channel_start"
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        mono.advance(HostTiming().repair_delay + 1)
        await wait_until(lambda: control.starts == 2)
        for boot in BOOTS[1:3]:
            await crash(supervisor, control, boot)
        await gate(supervisor, boot=BOOTS[3])
        mono.advance(module.CRASHES_SECONDS)
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: len(alerts.raised) == 3)
    assert [name for name, _ in alerts.raised] == ["host_failed", "host_crashing", "host_crashes_over"]


async def test_a_gateway_that_had_started_and_comes_back_has_its_whole_time_again(make):
    """It crashed during the probes, long after the start: launchd's new one is a new start."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=slow(first_heartbeat=0.3, start_most=0.4, probe=5.0))
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_id is not None)
        await asyncio.sleep(0.5)
        control.running, control.up, control.answer = "process-crashed-and-restarted", False, "startupz"
        supervisor.on_heartbeat("boot-bbbbbbbb", FULL)
        await asyncio.sleep(0.2)
        assert supervisor.state is GatewayState.STARTING
        control.up, control.answer = True, None
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert alerts.raised == []


async def test_one_whose_start_only_the_readiness_check_saw_has_its_whole_time_again_too(make):
    """Its heartbeat came before "started", so no look of the wait saw that it had started."""
    control = FakeControl()
    control.up = False  # a look between would say so; `ready` below says "started"
    supervisor, alerts, _ = make(control=control, timing=slow(first_heartbeat=0.3, start_most=0.4, probe=5.0))
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_id is not None)
        await asyncio.sleep(0.5)
        control.running, control.answer = "process-crashed-and-restarted", "startupz"
        supervisor.on_heartbeat("boot-bbbbbbbb", FULL)
        await asyncio.sleep(0.2)
        assert supervisor.state is GatewayState.STARTING
        control.up, control.answer = True, None
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert alerts.raised == []


async def test_a_pause_during_the_last_look_wins(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=slow(first_heartbeat=0.1))
    looked = supervisor._stopped_by_login

    async def by_login():
        supervisor.pause()
        return await looked()

    supervisor._stopped_by_login = by_login
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is not GatewayState.STARTING)
        await asyncio.sleep(0.05)
        assert (supervisor.state, supervisor.reason) == (GatewayState.HOLD, "paused")
    assert alerts.raised == []


async def test_a_look_that_raises_is_a_gateway_that_has_not_started(make):
    control = FakeControl()

    async def started():
        raise RuntimeError("boom")

    control.started = started
    supervisor, alerts, _ = make(control=control, timing=slow())
    async with running(supervisor):
        await asyncio.sleep(0.4)
        assert supervisor.state is GatewayState.STARTING
        await gate(supervisor)
    assert alerts.raised == []


async def test_a_replaced_gateways_heartbeat_does_not_begin_the_new_ones_gate(make):
    """Its files changed and its plugin did not: its last heartbeat was good, and said nothing of the new one."""
    control = outlived()
    supervisor, _, _ = make(control=control, timing=slow(first_heartbeat=0.5))
    supervisor.on_heartbeat("boot-old-old", FULL)
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        await asyncio.sleep(0.1)
        assert supervisor.probe_id is None
        await gate(supervisor, boot="boot-new-new")


async def test_a_gateway_a_repair_could_not_stop_is_taken_back(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=slow(repair_delay=0.05))

    async def stop():
        control.stops += 1
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)  # it runs on

    control.stop = stop
    async with running(supervisor):
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor)


async def test_the_owner_reads_once_that_a_start_takes_long(make):
    control = FakeControl(ready="startupz")
    control.up = False
    supervisor, alerts, _ = make(control=control, timing=slow(slow_start=0.1))
    async with running(supervisor):
        await wait_until(lambda: alerts.raised)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await asyncio.sleep(0.2)
        control.answer, control.up = None, True
        await gate(supervisor)
    assert alerts.raised == [("host_slow", {})]


class Upgrade:
    """An upgrade that is under way until told otherwise."""

    def __init__(self, supervisor):
        self.on = True
        supervisor.upgrading = lambda: self.on


async def test_during_an_upgrade_a_failure_that_is_repaired_is_told_to_nobody(make):
    supervisor, alerts, _ = make(timing=repairing())
    upgrade = Upgrade(supervisor)
    async with running(supervisor):
        await wait_until(lambda: supervisor.reason == "repair")
        await gate(supervisor)
        upgrade.on = False
        await asyncio.sleep(0.05)
    assert alerts.raised == []
    assert supervisor.last_failure is None


@pytest.mark.parametrize("where", ["stopped", "at the gate"])
async def test_an_upgrade_that_died_leaves_no_silence(make, where):
    control = FakeControl()
    timing = slow(repair_delay=60.0 if where == "stopped" else 0.02)
    supervisor, alerts, _ = make(control=control, timing=timing)
    upgrade = Upgrade(supervisor)
    async with running(supervisor):
        await wait_until(lambda: supervisor.last_failure is not None)
        if where == "at the gate":
            control.up = False
            await wait_until(lambda: control.starts == 2)
        assert alerts.raised == []
        upgrade.on = False
        await wait_until(lambda: alerts.raised)
        await asyncio.sleep(0.05)
    assert alerts.raised == [("host_failed", {"reason": "no_heartbeat"})]


async def test_what_only_the_owner_cures_is_told_during_an_upgrade_too(make):
    reason = "no model token: run klepa host login"
    supervisor, alerts, _ = make(control=FakeControl(start=reason), timing=repairing())
    Upgrade(supervisor)
    async with running(supervisor):
        await wait_until(lambda: alerts.raised)
    assert alerts.raised == [("host_failed", {"reason": f"start: {reason}"})]


# ---- repair step 1 (spec 9.4, acceptance 24) ------------------------------------------------------------------------


def repairing(**changes):
    return managed(**({"first_heartbeat": 0.2, "repair_delay": 0.05} | changes))


async def test_a_stopped_gateway_is_repaired_and_the_owner_hears_it_worked(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 2)
        assert supervisor.reason == "repair"
        await gate(supervisor)
    assert alerts.raised == [("host_failed", {"reason": "no_heartbeat"}), ("repair_done", {"reason": "no_heartbeat"})]


async def test_repair_gives_up_after_its_attempts(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=repairing(repair_attempts=2))
    async with running(supervisor):
        await wait_until(lambda: alerts.raised and alerts.raised[-1][0] == "repair_gave_up")
        assert control.starts == 3
        await asyncio.sleep(0.3)
        assert control.starts == 3
        assert supervisor.state is GatewayState.STOPPED
        supervisor.resume()
        await wait_until(lambda: control.starts == 4)
    assert alerts.raised[-1] == ("repair_gave_up", {"reason": "no_heartbeat", "attempts": 2})


async def test_a_silent_adapter_is_repaired(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=repairing(hold_after=1.0, hold_repair_after=0.1))
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.HOLD)
        await wait_until(lambda: control.starts == 2)
        assert control.stops >= 1
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert ("repair_done", {"reason": "silent"}) in alerts.raised


async def test_a_refused_model_token_is_not_repaired(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        await hook_probe_passes(supervisor)
        await model_answers(supervisor, ok=False, kind="auth")
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.3)
        assert control.starts == 1
        assert supervisor.reason == "model_auth"


async def test_a_paused_gateway_is_not_repaired(make):
    """On a clock of its own: on a slow runner the repair began before the pause was pressed (#443)."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, _, _ = make(control=control, mono=mono, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        mono.advance(0.3)  # past the first heartbeat's wait
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        supervisor.pause()
        mono.advance(10.0)  # long past the repair's delay
        await asyncio.sleep(0.3)
        assert control.starts == 1


async def test_a_gateway_that_keeps_exiting_is_repaired_once_the_delay_passed(make, monkeypatch):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=repairing(first_heartbeat=1.0, repair_delay=0.2))
    async with running(supervisor):
        for boot in ("boot-aaaaaaaa", "boot-bbbbbbbb", "boot-cccccccc"):
            await gate(supervisor, boot=boot)
            control.running = None
            await wait_until(lambda: control.running is not None or supervisor.state is GatewayState.STOPPED)
        assert supervisor.reason == "exited_repeatedly"
        await wait_until(lambda: control.starts == 4)
        assert supervisor.reason == "repair"
        await gate(supervisor, boot="boot-dddddddd")
        monkeypatch.setattr(module, "CRASHES_SECONDS", 0.05)  # and it stays up
        await wait_until(lambda: alerts.raised[-1] == ("host_crashes_over", {}))


class SlowStop(FakeControl):
    """A stop that takes a while, as launchctl bootout does: the owner may press Pause meanwhile."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.release = asyncio.Event()
        self.stopping = False

    async def stop(self):
        self.stopping = True
        if self.starts > 0 and self.stops > 0:
            await self.release.wait()
        await super().stop()


async def test_a_pause_during_a_repair_wins(make):
    """Final review C1. On a clock of its own, so the repair starts only when the test says so (#443)."""
    control, mono = SlowStop(), Clock(1000.0)
    supervisor, _, _ = make(control=control, mono=mono, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        mono.advance(0.3)  # past the first heartbeat's wait
        await wait_until(lambda: control.stops == 1 and supervisor.state is GatewayState.STOPPED)
        control.stopping = False
        mono.advance(0.1)  # past the repair's delay
        await wait_until(lambda: control.stopping)  # the repair's stop is under way
        supervisor.pause()
        control.release.set()
        await asyncio.sleep(0.3)
        assert (supervisor.state, supervisor.reason) == (GatewayState.HOLD, "paused")
        assert control.starts == 1


async def test_a_login_holds_off_repair_and_a_missing_token_is_not_repaired(make):
    """Final review I1: host login holds OpenClaw's state; a missing token needs the owner, not a restart."""
    # on a clock of its own, so the login is marked busy before the repair may start, however slow the runner (#443)
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, _, _ = make(control=control, mono=mono, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        mono.advance(0.3)  # past the first heartbeat's wait
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        control.login = "busy"
        mono.advance(10.0)  # long past the repair's delay: the busy login holds it off
        await asyncio.sleep(0.3)
        assert control.starts == 1
        control.login = None
        await wait_until(lambda: control.starts == 2)
    control = FakeControl(start="no model token: run klepa host login")
    supervisor, _, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.3)
        assert control.starts == 1


async def test_a_new_failure_waits_its_own_delay(make):
    """Final review I2: held for silence, then stopped by a bad heartbeat: the stop's delay counts from the stop. On a
    clock of its own: real naps ran out of order on a slow runner (#443)."""
    control, mono = FakeControl(), Clock(1000.0)
    timing = repairing(first_heartbeat=30.0, hold_after=180.0, hold_repair_after=300.0, repair_delay=120.0)
    supervisor, _, _ = make(control=control, mono=mono, timing=timing)
    async with running(supervisor):
        await gate(supervisor)
        mono.advance(181)
        await wait_until(lambda: supervisor.state is GatewayState.HOLD)
        mono.advance(119)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL | {"plugin_sha256": "xyz"})
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        mono.advance(119)  # past 120 s of the hold, not of the stop
        await asyncio.sleep(0.1)  # some turns of the loop
        assert control.starts == 1
        mono.advance(2)
        await wait_until(lambda: control.starts == 2)


async def test_after_giving_up_a_recovery_arms_repair_again_without_a_false_report(make):
    """Final review I3 and M1."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=repairing(repair_attempts=1))
    async with running(supervisor):
        await wait_until(lambda: alerts.raised and alerts.raised[-1][0] == "repair_gave_up")
        await gate(supervisor, boot="boot-bbbbbbbb")  # somebody started it by hand: a new boot passes the gate
        assert "repair_done" not in [name for name, _ in alerts.raised]
        supervisor.on_heartbeat("boot-bbbbbbbb", FULL | {"plugin_sha256": "xyz"})
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        # the attempt of the last six hours is spent, so the owner hears again at once, instead of nothing at all
        await wait_until(lambda: [name for name, _ in alerts.raised].count("repair_gave_up") == 2)


async def test_a_give_up_names_the_latest_reason(make):
    """#161: the attempts were spent on one failure, then another came; the owner hears the one that is there now."""
    from collections import deque

    supervisor, alerts, _ = make(control=FakeControl(), timing=repairing(repair_attempts=2))
    now = supervisor.mono()
    supervisor.state, supervisor.reason = GatewayState.STOPPED, "boot_refused"
    supervisor._repairing = "no_heartbeat"  # what the first attempt repaired
    supervisor._repairs = deque([now, now])
    supervisor._held_since = now - 10
    assert await supervisor._repair_if_due(now) is False
    assert alerts.raised[-1] == ("repair_gave_up", {"reason": "boot_refused", "attempts": 2})


async def test_a_model_the_account_no_longer_has_asks_the_owner_to_pick_one(make):
    """The owner picks the next model from the account's list (2026-12-08): the host runs meanwhile, and people get
    Core's apology."""
    supervisor, alerts, _ = make()
    gone: list[bool] = []
    supervisor.on_model_gone = lambda: gone.append(True)
    async with running(supervisor):
        await hook_probe_passes(supervisor)
        await model_answers(supervisor, ok=False, kind="model")
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert gone == [True]  # asked once: a missing model does not come back by asking again
    assert alerts.raised == []


async def test_a_model_the_gateway_does_not_know_stops_it_and_asks_the_owner_to_pick_one(make):
    """OpenClaw refuses a model it does not know before any hook runs, so the probe's turn never comes: the account's
    list tells a missing model from a broken gateway (live trial, 2026-12-08)."""
    supervisor, alerts, _ = make(timing=HostTiming(first_heartbeat=1.0, probe=0.2, tick=0.01))
    gone: list[bool] = []
    supervisor.on_model_gone = lambda: gone.append(True)
    supervisor.model_offered = lambda: False
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "model"
    assert gone == [True]
    assert alerts.raised == []  # the offer is the owner's message, not "the gateway failed"


@pytest.mark.parametrize("offered", [True, None])  # in the list, or the list unknown
async def test_a_probe_that_fails_while_the_model_is_offered_is_a_gateway_failure(make, offered):
    supervisor, alerts, _ = make(timing=HostTiming(first_heartbeat=1.0, probe=0.2, tick=0.01))
    gone: list[bool] = []
    supervisor.on_model_gone = lambda: gone.append(True)
    supervisor.model_offered = lambda: offered
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "probe"
    assert gone == []
    assert [name for name, _ in alerts.raised] == ["host_failed"]


async def test_a_gateway_stopped_for_its_model_is_not_repaired(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=repairing(probe=0.2))
    supervisor.on_model_gone = lambda: None
    supervisor.model_offered = lambda: False
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.3)
        assert control.starts == 1  # restarting cannot bring a model back: the owner's pick does
        assert supervisor.reason == "model"


async def test_the_channel_is_closed_at_cores_start(make):
    channel = FakeChannel()
    supervisor, _, _ = make(control=outlived(), channel=channel)
    async with running(supervisor):
        await wait_until(lambda: channel.closes == 1)
    assert channel.opens == 0


async def test_channel_opens_on_running_and_closes_when_the_heartbeat_goes_stale(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, _, _ = make(control=outlived(), mono=mono, channel=channel)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        assert (channel.opens, channel.closes) == (1, 1)  # the close at the start
        mono.advance(16)  # past release_within: the token goes long before HOLD (180 s)
        await wait_until(lambda: not channel.is_open)
        assert supervisor.state is GatewayState.RUNNING
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)  # the same boot is back
        await wait_until(lambda: channel.is_open)
    assert channel.opens == 2


async def test_pause_keeps_the_channel_open(make):
    """1b-3: in one-bot mode the System tab's Resume comes through OpenClaw's channel; paused, Core answers the
    family's messages itself (spec §7: a HOLD route needs no model), and turns stay blocked."""
    channel = FakeChannel()
    supervisor, _, _ = make(channel=channel)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        supervisor.pause()
        await asyncio.sleep(0.05)
        assert channel.is_open
        assert supervisor.state is GatewayState.HOLD
        assert not supervisor.may_release()
    assert channel.opens == 1


async def test_a_paused_core_opens_the_channel_on_a_fresh_heartbeat_and_closes_it_when_stale(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, _, _ = make(mono=mono, channel=channel)
    supervisor.pause()
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: channel.is_open)
        assert supervisor.state is GatewayState.HOLD
        mono.advance(16)
        await wait_until(lambda: not channel.is_open)


async def test_after_a_restore_the_channel_waits_until_the_talks_began_anew_unless_paused(make):
    """#1264: a message that came while they began anew was dropped by OpenClaw, and nobody heard of it."""
    channel, waits = FakeChannel(), [True]
    supervisor, _, _ = make(channel=channel)
    supervisor.channel_waits = lambda: waits[0]
    async with running(supervisor):
        await gate(supervisor)
        await asyncio.sleep(0.05)
        assert supervisor.may_release()  # the gateway takes the calls that begin them anew
        assert channel.opens == 0
        supervisor.pause()  # Resume may come through the channel
        await wait_until(lambda: channel.is_open)
        supervisor.resume()
        await wait_until(lambda: not channel.is_open)
        await gate(supervisor, "boot-bbbbbbbb")
        await asyncio.sleep(0.05)
        assert channel.opens == 1
        waits[0] = False
        await wait_until(lambda: channel.is_open)


async def test_a_channel_lost_while_paused_keeps_the_pause(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, _, _ = make(control=outlived(), mono=mono, channel=channel)
    supervisor.pause()
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: channel.is_open)
        channel.status = False
        mono.advance(31)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: channel.closes >= 2)
        await asyncio.sleep(0.05)
        assert (supervisor.state, supervisor.reason) == (GatewayState.HOLD, "paused")


async def test_a_channel_that_keeps_dying_while_paused_is_told(make):
    """#323: Resume comes through the channel, and nobody heard that it does not stay open."""
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, alerts, _ = make(control=outlived(), mono=mono, channel=channel)
    supervisor.pause()
    async with running(supervisor):
        for lost in range(1, 4):
            channel.status = True
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await wait_until(lambda: channel.is_open)
            assert alerts.raised == []
            closes = channel.closes
            channel.status = False
            mono.advance(31)
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await wait_until(lambda before=closes: channel.closes > before)
            if lost < 3:
                assert alerts.raised == []
        await wait_until(lambda: alerts.raised)
        assert alerts.raised == [("channel_lost_paused", {})]
        assert (supervisor.state, supervisor.reason) == (GatewayState.HOLD, "paused")


async def test_a_new_boot_closes_the_channel_before_its_gate(make):
    channel = FakeChannel()
    supervisor, _, _ = make(channel=channel)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        supervisor.on_heartbeat("boot-bbbbbbbb", FULL)
        await wait_until(lambda: not channel.is_open)
        await gate(supervisor, "boot-bbbbbbbb")
        await wait_until(lambda: channel.is_open)


async def test_a_stop_that_cannot_be_confirmed_stops_the_gateway(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    control = FakeControl()
    supervisor, alerts, _ = make(mono=mono, channel=channel, control=control)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        channel.close_answer = False
        mono.advance(16)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "channel_stop_unconfirmed"
    assert control.stops == 1
    assert ("host_failed", {"reason": "channel_stop_unconfirmed"}) in alerts.raised


async def test_a_channel_that_stopped_by_itself_is_noticed(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, _, _ = make(mono=mono, channel=channel, timing=HostTiming(tick=0.01))
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        channel.status = False  # the channel stopped by itself
        mono.advance(31)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STARTING)
        assert supervisor.reason == "channel_lost"
        assert not channel.is_open


class AgentProbes:
    """The agent RPC as the channel-mode gate uses it: it records each probe's session and answers as told."""

    def __init__(self, answer=None, model_error=None, refusals=()):
        self.refusals = list(refusals)  # how OpenClaw refuses the next runs, whichever probe's
        self.refusing = asyncio.Event()  # cleared: it takes its time to
        self.refusing.set()
        self.refused = lambda: None  # called in the moment a refusal is there, before anyone can look
        self.keys = []
        self.forgotten = []
        self.answer = answer
        self.model_error = model_error  # how `gateway call agent` fails when the model refused the run
        self.hold = asyncio.Event()

    async def run(self, key, budget):
        self.keys.append(key)
        if self.refusals:
            await self.refusing.wait()
            self.refused()
            raise HostRuntimeError(self.refusals.pop(0))
        if self.model_error is not None and ":klepa-modelprobe:" in key:
            raise HostRuntimeError(self.model_error)
        if self.answer is None:
            await self.hold.wait()  # the run lasts until the turn ends
        return self.answer

    async def forget(self, key):
        self.forgotten.append(key)


async def test_the_gate_probes_through_the_agent_rpc(make):
    supervisor, _, queue = make()
    probes = AgentProbes()
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        assert re.fullmatch(r"agent:main:klepa-probe:[0-9a-f]{12}", supervisor.probe_key)
        assert supervisor.probe_id < 0
        supervisor.on_probe_turn(supervisor.probe_id)  # the adapter saw the run and blocked it
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.model_probe_key is not None)
        assert re.fullmatch(r"agent:main:klepa-modelprobe:[0-9a-f]{12}", supervisor.model_probe_key)
        supervisor.on_model_probe_reply(supervisor.model_probe_id, True, None)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
        await wait_until(lambda: len(probes.forgotten) == 2)
    assert probes.forgotten == probes.keys  # each probe's session is deleted after it
    assert len(set(probes.keys)) == 2
    assert (
        queue.conn.execute("SELECT COUNT(*) FROM host_message WHERE kind IN ('probe', 'model_probe')").fetchone()[0]
        == 0
    )


async def test_the_model_probe_passes_on_the_rpcs_own_answer(make):
    supervisor, _, _ = make()
    probes = AgentProbes(answer={"payloads": [{"text": "ok"}]})
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)


def failed_call(message, code="UNAVAILABLE"):
    """How Core's own call fails, as the gate reads it."""
    return str(GatewayCallError("agent", code, message, sent=True))


# OpenClaw 2026.12.16's answer to the agent RPC when the provider refused the token, as a live gateway gave it
REFUSED_TOKEN = failed_call(
    "\u26a0\ufe0f Couldn't sign in to the AI service. Sign in again under Models in the OpenClaw app or run "
    "`openclaw configure`. | 401"
)


@pytest.mark.parametrize("error", [REFUSED_TOKEN, REFUSED_TOKEN.replace("| 401", "| 403")])
async def test_a_token_the_model_refuses_stops_the_channel_gate_with_the_login_alert(make, error):
    """#540: in channel mode the model probe is an agent RPC that fails with the provider's refusal; the gate reads it
    as a refused token, not as silence, and the owner is told to log in again."""
    supervisor, alerts, _ = make()
    probes = AgentProbes(model_error=error)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "model_auth"
    assert alerts.raised == [("host_model_auth", {"reason": "model_auth"})]
    assert len([key for key in probes.keys if ":klepa-modelprobe:" in key]) == 1  # asking again does not help


@pytest.mark.parametrize(
    ("status", "outcome"),
    [("401", "auth"), ("403", "auth"), ("410", "auth"), ("404", "model"), ("429", "other"), ("529", "other")],
)
def test_the_channel_model_probes_failure_is_read_by_its_status(status, outcome):
    """The review of #544: as the plugin reads a failed reply's reason (index.ts), a refused token or an expired
    session is a sign-in, a missing model the model's own, anything else the provider's error."""
    assert module._model_outcome({"error": REFUSED_TOKEN.replace("| 401", f"| {status}")}) == outcome


@pytest.mark.parametrize(
    "error",
    [
        REFUSED_TOKEN.replace("| 401", "| invalid_api_key"),  # a string code: unknown, so silence as before
        failed_call("no answer within 75 s", "TIMEOUT"),
        REFUSED_TOKEN.replace("| 401", "| 1006"),
    ],
)
def test_a_channel_model_probes_failure_without_a_status_is_silence(error):
    assert module._model_outcome({"error": error}) == "silent"


async def test_a_model_probe_rpc_that_fails_otherwise_is_asked_again(make):
    """Not every failed run is a refused token: a provider error without one is asked again, and then the host runs
    with the owner told the provider refuses."""
    supervisor, alerts, _ = make()
    probes = AgentProbes(model_error=REFUSED_TOKEN.replace("| 401", "| 529"))
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING, timeout=10)
    assert alerts.raised == [("host_model_unavailable", {"reason": "other"})]
    assert len([key for key in probes.keys if ":klepa-modelprobe:" in key]) > 1


async def test_a_model_probe_rpc_that_times_out_is_still_silence(make):
    supervisor, alerts, _ = make()
    probes = AgentProbes(model_error=failed_call("no answer within 75 s", "TIMEOUT"))
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=10)
    assert supervisor.reason == "model_silent"
    assert alerts.raised == [("host_failed", {"reason": "model_silent"})]  # as before #540: no login advice


async def test_a_probe_turn_that_never_comes_fails_the_channel_gate(make):
    supervisor, _, _ = make()
    probes = AgentProbes()
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "probe"
    assert supervisor.probe_key is None


# OpenClaw 2026.12.16's answer to a call that came seconds after its start (#706)
NOT_ADMITTED = REFUSED_TOKEN.replace(
    "\u26a0\ufe0f Couldn't sign in to the AI service. Sign in again under Models in the OpenClaw app or run "
    "`openclaw configure`. | 401",
    "agent turn was not durably admitted",
)


async def test_a_probe_openclaw_refuses_is_made_again_at_once(make):
    """#706: Core waited out the minute, stopped the host, and the repair came two minutes later."""
    assert "not durably admitted" in NOT_ADMITTED
    supervisor, alerts, _ = make(timing=managed(probe=30.0, probe_after_exit=30.0, probe_again=0.02))
    supervisor.model_offered = lambda: pytest.fail("the refusal says nothing of the model")
    probes = AgentProbes(refusals=[NOT_ADMITTED, NOT_ADMITTED])
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: len(probes.keys) == 3)
        assert supervisor.probe_key == probes.keys[-1]  # a session of its own
        probes.refusals = [NOT_ADMITTED]  # and the model probe's first
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: len(probes.keys) == 5)
        supervisor.on_model_probe_reply(supervisor.model_probe_id, True, None)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
        await wait_until(lambda: len(probes.forgotten) == 5)
    assert sorted(probes.forgotten) == sorted(probes.keys)
    assert alerts.raised == []
    assert supervisor.events.kinds().count("probe_refused") == 3


async def test_a_probe_openclaw_keeps_refusing_stops_the_host_by_that_name(make):
    supervisor, alerts, _ = make()
    supervisor.model_offered = lambda: False  # as on a stand whose model no list has
    probes = AgentProbes(refusals=[NOT_ADMITTED] * 200)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "probe_refused"
    assert alerts.raised == [("host_failed", {"reason": "probe_refused"})]  # never "the model is gone"
    assert 2 < len(probes.keys) < 10


@pytest.mark.parametrize("late", [0, 60], ids=["in time", "as its time ends"])
@pytest.mark.parametrize("asked", ["the hooks", "the model"])
async def test_a_probe_made_again_near_the_end_gets_its_time_before_it_is_called_silent(make, asked, late):
    """On a slow Mac the last try had begun and had no answer yet when the time was up: that was read as silence, and
    the owner was told that the model is gone, or silent. An answer that is there counts, however late it is seen."""
    mono = Clock(1000.0)
    timing = managed(
        probe=10.0, probe_after_exit=10.0, model_probe=10.0, probe_again=3.0, probe_fair=5.0, model_retries=()
    )
    supervisor, _, _ = make(mono=mono, timing=timing)
    supervisor.model_offered = lambda: False
    probes = AgentProbes(refusals=[NOT_ADMITTED] if asked == "the hooks" else [])
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        if asked == "the model":
            await wait_until(lambda: probes.keys)  # it has begun: the refusal below is the next one's
            probes.refusals = [NOT_ADMITTED]
            supervisor.on_probe_turn(supervisor.probe_id)
            supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.events.kinds().count("probe_refused") == 1)
        tries = len(probes.keys)
        probes.refusals = [NOT_ADMITTED] * 99
        probes.refusing.clear()
        mono.advance(11)  # the wait took longer than the time there was
        await wait_until(lambda: len(probes.keys) == tries + 1)
        await asyncio.sleep(0.2)
        assert supervisor.state is GatewayState.STARTING
        probes.refused = lambda: mono.advance(late)  # both at once: the next look finds the answer and the time over
        probes.refusing.set()
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "probe_refused"


async def test_a_probe_refused_for_a_model_that_is_gone_is_known_as_that(make):
    supervisor, _, _ = make()
    looks = [None, False]  # the list cannot be read at first
    supervisor.model_offered = lambda: looks.pop(0)
    probes = AgentProbes(refusals=[failed_call("Unknown model: anthropic/claude-test")] * 99)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "model"
    assert looks == []


async def test_a_probe_call_that_failed_once_blames_no_model(make):
    supervisor, alerts, _ = make(timing=managed(probe=30.0, probe_after_exit=30.0, probe_again=0.02))
    supervisor.model_offered = lambda: False  # as on a stand whose model no list has
    probes = AgentProbes(refusals=[failed_call("the gateway closed the connection (1006)", "CLOSED")])
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: len(probes.keys) == 2)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await model_answers(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert alerts.raised == []


async def test_a_turn_that_comes_while_the_list_is_asked_is_not_thrown_away(make):
    supervisor, alerts, _ = make()
    asked, answer = threading.Event(), threading.Event()

    def slow():
        asked.set()
        answer.wait(5)
        return True

    supervisor.model_offered = slow
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(asked.is_set)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        answer.set()
        await model_answers(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)
    assert alerts.raised == []


async def test_hooks_that_stay_silent_after_a_refusal_are_not_called_refused(make):
    supervisor, _, _ = make()
    probes = AgentProbes(refusals=[NOT_ADMITTED])
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=5)
    assert supervisor.reason == "probe"
    assert len(probes.keys) == 2


async def test_a_model_probe_openclaw_keeps_refusing_is_no_silence_of_the_models(make):
    supervisor, _, _ = make()
    probes = AgentProbes(model_error=NOT_ADMITTED)
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED, timeout=10)
    assert supervisor.reason == "probe_refused"


async def test_an_unconfirmed_stop_at_cores_start_restarts_the_gateway_quietly(make):
    # At Core's start the gateway is often not running yet, so nobody confirms the stop (live run of 1b-1): one that
    # outlived Core may still hold the token in memory, so it is stopped, and started again, without an alarm.
    channel = FakeChannel(closes=False)
    control = FakeControl()
    control.running = "process-old"  # a gateway that outlived Core
    supervisor, alerts, _ = make(channel=channel, control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        await asyncio.sleep(0.05)
        assert control.stops == 1
    assert supervisor.state is GatewayState.STARTING
    assert alerts.raised == []


async def test_core_start_with_no_gateway_running_only_scrubs(make):
    # review I2 / minor 4: nothing to confirm when no gateway runs; the launcher deletes the file at its start anyway
    channel = FakeChannel(closes=False)
    control = FakeControl()
    supervisor, alerts, _ = make(channel=channel, control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
    assert (channel.scrubs, channel.closes, control.stops) == (2, 0, 0)  # at the start, and at the stop
    assert alerts.raised == []


async def test_a_gateway_that_died_needs_no_confirmed_stop(make):
    # review I2: the token died with the process, and the launcher deletes the file before the next one
    mono = Clock(1000.0)
    channel = FakeChannel(closes=False)
    control = FakeControl()
    supervisor, alerts, _ = make(mono=mono, channel=channel, control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        control.running = None  # it crashed; KeepAlive has not brought it back yet
        mono.advance(16)
        await wait_until(lambda: not channel.is_open)
        await asyncio.sleep(0.05)
    assert all(fields.get("reason") != "channel_stop_unconfirmed" for _, fields in alerts.raised)
    assert supervisor.reason != "channel_stop_unconfirmed"


async def test_a_channel_that_will_not_start_backs_off_then_stops_the_host(make):
    # review I3: no start every second, and the owner hears of it
    mono = Clock(1000.0)
    channel = FakeChannel()
    channel.open_answer = False
    supervisor, alerts, _ = make(mono=mono, channel=channel)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.opens == 1)
        await asyncio.sleep(0.1)
        assert channel.opens == 1  # backed off
        for _ in range(4):  # past each back-off, and never so long that the heartbeat holds the host
            mono.advance(30)
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await asyncio.sleep(0.05)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "channel_start"
    assert ("host_failed", {"reason": "channel_start"}) in alerts.raised
    assert channel.opens == 3


async def test_a_channel_lost_again_and_again_stops_the_host(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, alerts, _ = make(
        mono=mono,
        channel=channel,
        timing=HostTiming(tick=0.01, first_heartbeat=1.0, probe=1.0, model_probe=1.0, model_retries=(0.05,)),
    )
    async with running(supervisor):
        for _ in range(3):
            await gate(supervisor)
            await wait_until(lambda: channel.is_open)
            channel.status = False
            mono.advance(31)
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await wait_until(lambda: not channel.is_open)
            channel.status = True
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "channel_lost"
    assert ("host_failed", {"reason": "channel_lost"}) in alerts.raised


async def test_cores_stop_closes_the_channel(make):
    # review I4: while Core is down nothing polls the family bot; its messages wait at Telegram
    channel = FakeChannel()
    supervisor, _, _ = make(control=outlived(), channel=channel)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
    assert not channel.is_open
    assert channel.closes == 2  # at the start, and at the stop


async def test_a_failed_start_in_a_new_process_is_never_taken_for_a_gone_gateway(make):
    # re-review of 1b-1: the process is the one of the latest start, not of an earlier, crashed one
    mono = Clock(1000.0)
    channel = FakeChannel(closes=False)
    control = FakeControl()
    supervisor, _, _ = make(mono=mono, channel=channel, control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)  # opened in process-1
        control.running = "process-2"  # it crashed and KeepAlive started another
        mono.advance(1)
        await wait_until(lambda: not channel.is_open)  # gone with process-1
        channel.open_answer, channel.stuck_open = False, True
        await gate(supervisor)
        await wait_until(lambda: channel.opens == 2)
        assert channel.is_open
        mono.advance(16)  # the heartbeat goes stale: process-2 must confirm its stop, or be stopped
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "channel_stop_unconfirmed"


def test_resume_starts_the_replay_window_of_what_the_pause_held(make, core_db):
    _, conn, _ = core_db
    supervisor, _, _ = make(channel=FakeChannel())
    conn.execute(
        "INSERT INTO host_message(kind, chat_id, message_id, sender_id, date, created_at, spooled_at) "
        "VALUES ('text', 1, 10, 1, 0, 100.0, 100.0), ('text', 1, 11, 1, 0, 100.0, NULL)"
    )
    supervisor.pause()
    supervisor.resume()
    stamps = [row[0] for row in conn.execute("SELECT spooled_at FROM host_message ORDER BY message_id")]
    assert stamps[0] > 1_000_000
    assert stamps[1] is None


def test_resume_gives_back_the_time_a_pause_took_from_a_blocked_turn(make, core_db):
    """#345: across a restart of Core too, and from the first press of Pause."""
    _, conn, _ = core_db
    supervisor, _, _ = make(channel=FakeChannel())
    now = time.time()
    conn.execute(
        "INSERT INTO host_message(id, kind, chat_id, message_id, sender_id, date, created_at) "
        "VALUES (1, 'attachment', 1, 10, 1, 0, ?), (2, 'text', 1, 11, 1, 0, ?)",
        (now - 3700, now - 3700),
    )
    conn.execute("INSERT INTO host_update(update_id, host_message_id, issued_at) VALUES (1, 1, ?)", (now - 3650,))
    conn.executemany(
        "INSERT INTO host_run(run_id, boot_id, host_message_id, ended_at) VALUES (?, 'boot', ?, ?)",
        [("run-1", 1, now - 3590), ("run-2", 2, now - 3590)],
    )
    supervisor.pause()
    conn.execute("UPDATE host_setting SET value = ? WHERE key = 'paused_at'", (str(now - 3600),))
    supervisor.pause()
    again, _, _ = make(channel=FakeChannel())
    again.resume()
    assert conn.execute("SELECT issued_at FROM host_update").fetchone()[0] == pytest.approx(now - 50, abs=5)
    assert conn.execute("SELECT spooled_at FROM host_message WHERE id = 2").fetchone()[0] >= now
    issued = conn.execute("SELECT issued_at FROM host_update").fetchone()[0]
    again.resume()  # Resume with no pause gives nothing
    assert conn.execute("SELECT issued_at FROM host_update").fetchone()[0] == issued


# ---- 1b-7b-3 (#322): the gate is quiet, and Core may peek at the System tab, only once nothing polls ----
async def test_with_no_gateway_at_cores_start_the_channel_is_quiet(make):
    channel = FakeChannel()
    channel.quiet = False
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=managed(), channel=channel)
    async with running(supervisor):
        await wait_until(lambda: channel.scrubs >= 1)
        assert channel.quiet is True
    assert channel.closes == 0  # nothing to close: no gateway held the token


async def test_a_channel_whose_gateway_is_gone_is_quiet(make):
    channel = FakeChannel(closes=False)  # a stop nobody confirms
    channel.quiet = False
    channel.is_open = True
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=managed(), channel=channel)
    control.running = None  # the gateway that held the token died
    assert await supervisor._close_channel() is True
    assert channel.quiet is True
    assert channel.is_open is False


async def test_a_closed_channel_whose_gateway_was_stopped_becomes_quiet(make):
    """Review of 1b-7b-3, I1: an unconfirmed close ends in a forced stop; once no gateway runs, the System tab is
    peeked."""
    channel = FakeChannel()
    channel.quiet = False
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=managed(), channel=channel)
    control.running = "process-1"
    await supervisor._sync_channel()
    assert channel.quiet is False  # a gateway runs: OpenClaw may poll any moment
    control.running = None
    supervisor._quiet_checked = float("-inf")
    await supervisor._sync_channel()
    assert channel.quiet is True
    assert channel.scrubs >= 1


async def test_the_model_probe_can_run_on_a_member_agent(make):
    """#494: members' agents inherit main's sign-in; the gate's model call runs on one of them, so a start (an upgrade
    among them) passes only if a member's turn can reach the model (spec 5.1)."""
    supervisor, _, _ = make()
    probes = AgentProbes()
    supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
    supervisor.model_probe_agent = "m1"
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.probe_key is not None)
        assert supervisor.probe_key.startswith("agent:main:klepa-probe:")  # the hook probe stays Core's
        supervisor.on_probe_turn(supervisor.probe_id)
        supervisor.on_probe_blocked()
        await wait_until(lambda: supervisor.model_probe_key is not None)
        assert re.fullmatch(r"agent:m1:klepa-modelprobe:[0-9a-f]{12}", supervisor.model_probe_key)
        supervisor.on_model_probe_reply(supervisor.model_probe_id, True, None)
        await wait_until(lambda: supervisor.state is GatewayState.RUNNING)


# ---- a gateway that crashes and that launchd brings back by itself (#844, #762) ----


async def crash(supervisor, control, boot, at="probe"):
    """The gateway beats as `boot`, gets as far as `at`, and dies; launchd has the next one up before Core looks."""
    await wait_until(lambda: supervisor.on_heartbeat(boot, FULL) is not None and supervisor.boot_id == boot)
    if at == "running":
        await gate(supervisor, boot=boot)
    else:
        await wait_until(lambda: supervisor.probe_id is not None)
    control.running = f"process-after-{boot}"


BOOTS = [f"boot-{letter * 8}" for letter in "abcdefgh"]


@pytest.mark.parametrize("at", ["probe", "running"])
async def test_a_gateway_that_crashes_again_and_again_is_stopped_and_the_owner_told_once(make, at):
    """#844: one that died of the gate's own probe began the gate anew for ever, and nobody heard. #762: one that died
    soon after it was ready, the same."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, mono=Clock(1000.0), timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot, at)
            assert supervisor.state is not GatewayState.STOPPED
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "exited_repeatedly"
    assert (control.starts, control.stops) == (1, 1)
    assert alerts.raised == [("host_crashing", {})]


async def test_slow_starts_that_crash_are_counted_in_a_row(make):
    """On a busy Mac a start takes minutes: three such never fall into ten."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed(probe=9999.0, probe_after_exit=9999.0))
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot)
            mono.advance(module.RESTART_WINDOW_SECONDS)
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert supervisor.reason == "exited_repeatedly"
    assert alerts.raised == [("host_crashing", {})]


async def test_a_gateway_that_runs_between_its_crashes_goes_on_and_the_owner_hears_it_once(make):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:6]:
            await crash(supervisor, control, boot, "running")
            assert alerts.raised == ([] if boot in BOOTS[:2] else [("host_crashing", {})])
            mono.advance(module.RESTART_WINDOW_SECONDS + 60)
        assert supervisor.state is not GatewayState.STOPPED


async def test_crashes_an_hour_apart_are_nothing_to_tell(make):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:4]:
            await crash(supervisor, control, boot, "running")
            mono.advance(module.CRASHES_SECONDS + 1)
    assert alerts.raised == []


async def test_a_gateway_that_crashed_works_again_only_once_it_stayed_up(make):
    """It passed the gate after each repair and crashed again: the owner read "works again" three times."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=repairing(first_heartbeat=60.0))
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot, "running")
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        mono.advance(1.0)
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor, boot=BOOTS[4])
        mono.advance(module.CRASHES_SECONDS - 1)
        supervisor.on_heartbeat(BOOTS[4], FULL)
        await asyncio.sleep(0.05)
        assert alerts.raised == [("host_crashing", {})]
        mono.advance(1)
        await wait_until(lambda: len(alerts.raised) == 2)
        await asyncio.sleep(0.05)
    assert alerts.raised[1:] == [("host_crashes_over", {})]


async def test_a_gateway_that_crashes_after_every_repair_is_left_to_the_owner(make):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=repairing(first_heartbeat=60.0))
    number = 0
    async with running(supervisor):
        for attempt in range(supervisor.timing.repair_attempts + 1):
            await wait_until(lambda n=attempt: control.starts == n + 1)
            for _ in range(4):
                if supervisor.state is GatewayState.STOPPED:
                    break
                await gate(supervisor, boot=f"boot-{number:08d}")
                number += 1
                control.running = f"process-after-{number}"
                supervisor.on_heartbeat(f"boot-{number:08d}", FULL)
                await asyncio.sleep(0.05)
            mono.advance(1.0)
        await wait_until(lambda: len(alerts.raised) == 2)
        await asyncio.sleep(0.05)
    assert alerts.raised == [("host_crashing", {}), ("host_crashes_go_on", {})]


async def test_resume_forgets_the_crashes_before_it(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, mono=Clock(1000.0), timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot, "running")
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        supervisor.resume()
        await wait_until(lambda: control.starts == 2)
        await crash(supervisor, control, BOOTS[4], "running")
        await gate(supervisor, boot=BOOTS[5])


async def test_crashes_while_paused_stop_the_gateway_too(make):
    """Resume, and the family's messages, come through it: the owner hears of it as of any other."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        supervisor.pause()
        for boot in BOOTS[1:4]:
            supervisor.on_heartbeat(boot, FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        assert supervisor.paused
    # nothing is repaired during the pause: the owner reads what to press
    assert alerts.raised == [("host_crashing", {}), ("host_crashes_go_on", {})]


async def test_a_gateway_that_goes_down_for_good_in_a_pause_is_told_in_one_message(make):
    """Not "I am trying to mend it, there is nothing for you to do" beside "press Resume"."""
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        supervisor.pause()
        supervisor._in_a_row = 2
        supervisor._exits.extend([supervisor.mono()] * 2)
        supervisor.on_heartbeat(BOOTS[1], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_crashes_go_on", {})]


async def test_rare_crashes_during_a_long_pause_stop_nothing(make):
    """No gate runs then that would end the row."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        supervisor.pause()
        for boot in BOOTS[1:6]:
            mono.advance(module.CRASHES_SECONDS + 1)
            supervisor.on_heartbeat(boot, FULL)
            await asyncio.sleep(0.03)
        assert supervisor.state is GatewayState.HOLD
    assert alerts.raised == []


@pytest.mark.parametrize("paused", [False, True])
async def test_the_restarts_core_makes_itself_are_no_crashes(make, paused):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        if paused:
            supervisor.pause()
        for number, boot in enumerate(BOOTS[1:6], start=2):
            control.login, control.running = "stopped", None
            await wait_until(lambda n=number: control.starts == n)
            control.login = None
            if paused:
                supervisor.on_heartbeat(boot, FULL)
            else:
                await gate(supervisor, boot=boot)
        assert supervisor.state is (GatewayState.HOLD if paused else GatewayState.RUNNING)
    assert alerts.raised == []


async def test_a_repair_is_no_crash(make):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        for number, boot in enumerate(BOOTS[1:3], start=2):
            mono.advance(HostTiming().hold_after + 1)
            await wait_until(lambda: supervisor.state is GatewayState.HOLD)
            mono.advance(HostTiming().hold_repair_after + 1)
            await wait_until(lambda n=number: control.starts == n)
            await gate(supervisor, boot=boot)
        assert not supervisor._exits
    assert "host_crashing" not in [name for name, _ in alerts.raised]


async def test_two_crashes_that_healed_by_themselves_are_told_over_too(make):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:2]:
            await crash(supervisor, control, boot, "running")
        await gate(supervisor, boot=BOOTS[2])
        mono.advance(module.CRASHES_SECONDS)
        supervisor.on_heartbeat(BOOTS[2], FULL)
        await wait_until(lambda: len(alerts.raised) == 2)
        await asyncio.sleep(0.05)
    assert alerts.raised == [("host_crashing", {}), ("host_crashes_over", {})]


async def test_the_all_clear_goes_only_to_one_who_heard_of_the_trouble(make):
    """The owner's rule: no message when all is well."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    said = alerts.raise_
    alerts.raise_ = lambda name, **fields: False  # nobody to tell: the service bot is not bound yet
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot, "running")
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        mono.advance(HostTiming().repair_delay + 1)
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor, boot=BOOTS[4])
        alerts.raise_ = said
        mono.advance(module.CRASHES_SECONDS)
        supervisor.on_heartbeat(BOOTS[4], FULL)
        await asyncio.sleep(0.1)
        assert supervisor.state is GatewayState.RUNNING
    assert alerts.raised == []


async def test_the_all_clear_comes_after_the_owners_resume_too(make):
    """They read that she could not mend it, and pressed: an hour later they hear that it helped."""
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, alerts, _ = make(control=control, mono=mono, timing=managed())
    async with running(supervisor):
        for boot in BOOTS[:3]:
            await crash(supervisor, control, boot, "running")
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        supervisor.resume()
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor, boot=BOOTS[4])
        mono.advance(module.CRASHES_SECONDS)
        supervisor.on_heartbeat(BOOTS[4], FULL)
        await wait_until(lambda: len(alerts.raised) == 2)
    assert alerts.raised == [("host_crashing", {}), ("host_crashes_over", {})]


async def test_crashes_an_upgrade_kept_back_are_told_when_they_go_on_after_it(make):
    control = FakeControl()
    supervisor, alerts, _ = make(control=control, mono=Clock(1000.0), timing=managed())
    supervisor.upgrading = lambda: True
    async with running(supervisor):
        for boot in BOOTS[:2]:
            await crash(supervisor, control, boot)
        await gate(supervisor, boot=BOOTS[2])
        supervisor.upgrading = lambda: False
        supervisor.on_heartbeat(BOOTS[3], FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_crashing", {})]


# ---- an upgrade while the owner's Pause lasts (#842) ----


async def test_a_paused_gateway_that_beats_steadily_is_well(make):
    control, mono = FakeControl(), Clock(1000.0)
    supervisor, _, _ = make(control=control, mono=mono, timing=managed())
    supervisor.pause()
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        supervisor.on_heartbeat(BOOTS[0], FULL)
        await asyncio.sleep(0.05)
        mono.advance(module.PAUSED_STEADY_SECONDS - 1)
        supervisor.on_heartbeat(BOOTS[0], FULL)
        await asyncio.sleep(0.05)
        assert not supervisor.well_while_paused()
        assert _gate_of(SimpleNamespace(supervisor=supervisor))() == "HOLD"
        mono.advance(1)
        await wait_until(supervisor.well_while_paused)
        assert (supervisor.state, supervisor.paused) == (GatewayState.HOLD, True)
        assert (
            _gate_of(SimpleNamespace(supervisor=supervisor))() == "RUNNING"
        )  # what an upgrade of any version waits for
        supervisor.on_heartbeat(BOOTS[1], FULL)  # another gateway in its place is another matter
        assert not supervisor.well_while_paused()
        await asyncio.sleep(0.05)
        mono.advance(module.PAUSED_STEADY_SECONDS)
        await asyncio.sleep(0.05)
        assert not supervisor.well_while_paused()  # it beats no more
        supervisor.on_heartbeat(BOOTS[1], FULL)
        await wait_until(supervisor.well_while_paused)
        supervisor.resume()
        assert not supervisor.well_while_paused()


@pytest.mark.parametrize("answer", ["startupz", PermissionError(13, "no")])
async def test_a_paused_gateway_that_is_not_ready_is_not_well(make, answer):
    control, mono = FakeControl(answer), Clock(1000.0)
    supervisor, _, _ = make(control=control, mono=mono, timing=managed())
    supervisor.pause()
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        supervisor.on_heartbeat(BOOTS[0], FULL)
        await asyncio.sleep(0.05)
        mono.advance(module.PAUSED_STEADY_SECONDS)
        supervisor.on_heartbeat(BOOTS[0], FULL)
        await wait_until(lambda: supervisor.last_failure is not None)
        assert not supervisor.well_while_paused()
        control.answer = None
        mono.advance(module.PAUSED_LOOK_SECONDS)
        supervisor.on_heartbeat(BOOTS[0], FULL)
        await wait_until(supervisor.well_while_paused)
    assert supervisor.last_failure is None
