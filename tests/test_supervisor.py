import asyncio
import contextlib
import re

import pytest

from helpers import Clock, host_peers, wait_until
from klepa_core.events import EventLog
from klepa_core.host import supervisor as module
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


class FakeControl:
    """Core's control of the gateway. Managed: Core starts it and watches its process, as with launchd."""

    def __init__(self, ready=None, *, managed=False, start=None):
        self.answer = ready
        self.managed = managed
        self.start_answer = start
        self.stops = 0
        self.starts = 0
        self.running = None
        self.login = None  # host login: "busy" while it runs, "stopped" once it stopped the gateway and finished

    def login_state(self):
        state = self.login
        if state == "stopped":
            self.login = None  # read once, as the mark is removed
        return state

    async def start(self):
        self.starts += 1
        if isinstance(self.start_answer, Exception):
            raise self.start_answer
        if self.start_answer is None and self.running is None:
            self.running = f"process-{self.starts}"
        return self.start_answer

    async def ready(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def stop(self):
        self.stops += 1
        self.running = None

    async def process(self):
        if self.running == "unknown":
            raise module.GatewayUnknown("launchctl print failed")
        return self.running


@pytest.fixture
def make(core_db):
    cfg, conn, journal = core_db

    def build(*, mono=None, control=None, timing=None, on_hold=None, channel=None, fake_api_probe=False):
        """The gate probes through the agent RPC, as channel mode does (#442); `fake_api_probe`: v2's probe, a message
        of the probe peer served by the fake Bot API (v2: goes in PR 3b)."""
        queue = HostQueue(conn, journal, cfg.members_by_telegram_id(), host_peers(cfg, PEER))
        alerts = FakeAlerts()
        supervisor = Supervisor(
            conn,
            queue,
            EventLog(conn),
            alerts=alerts,
            control=control or FakeControl(),
            timing=timing
            or HostTiming(first_heartbeat=1.0, probe=1.0, model_probe=1.0, tick=0.01, model_retries=(0.05, 0.05)),
            on_hold=on_hold,
            channel=channel,
            **({"mono": mono} if mono is not None else {}),
        )
        if not fake_api_probe:
            probes = AgentProbes()
            supervisor.agent_probe, supervisor.forget_session = probes.run, probes.forget
        return supervisor, alerts, queue

    return build


def managed(**changes):
    """Timings for Core's own gateway: its process is checked at every step."""
    timing = {"first_heartbeat": 1.0, "probe": 1.0, "probe_after_exit": 1.0, "model_probe": 1.0, "process_check": 0.01}
    timing["tick"] = 0.01
    timing["model_retries"] = (0.05,)
    return HostTiming(**(timing | changes))


@contextlib.asynccontextmanager
async def running(supervisor):
    stop = asyncio.Event()
    task = asyncio.create_task(supervisor.run(stop))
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
    supervisor.on_heartbeat(boot, FULL)

    def answered():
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
        probe = supervisor.probe_id
        assert supervisor.may_serve(probe, "probe")
        assert not supervisor.may_serve(1, "text")
        supervisor.on_probe_turn(probe)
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
        assert supervisor.may_serve(1, "text")
        mono.advance(16)
        assert not supervisor.may_release()  # sends wait at once (spec 4.2)
        assert not supervisor.may_serve(1, "text")  # and so do new messages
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


async def test_a_host_that_stops_polling_raises_an_alert(make):
    mono = Clock(1000.0)
    supervisor, alerts, _ = make(mono=mono, timing=HostTiming(tick=0.01, not_polling=300))
    async with running(supervisor):
        await gate(supervisor)
        supervisor.on_poll()
        mono.advance(200)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await asyncio.sleep(0.05)
        assert alerts.raised == []
        mono.advance(101)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: ("host_not_polling", {}) in alerts.raised)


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
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
        await gate(supervisor)
    assert supervisor.gated_process == "process-1"
    broken = FakeControl(managed=True, start="config: not installed")
    supervisor, alerts, _ = make(control=broken, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_failed", {"reason": "start: config: not installed"})]


async def test_a_start_that_raises_is_a_failed_start_the_owner_hears_of(make):
    """A full disk or a folder with the wrong mode inside the start: STOPPED with an alert, never a loop that dies
    and leaves the host STARTING in silence."""
    control = FakeControl(managed=True, start=OSError(28, "No space left on device"))
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_failed", {"reason": "start: OSError"})]
    assert control.stops == 1


async def test_a_readiness_check_that_raises_fails_the_gate(make):
    control = FakeControl(PermissionError(13, "Permission denied"), managed=True)
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
    assert alerts.raised == [("host_failed", {"reason": "ready: PermissionError"})]


async def test_a_gateway_that_exits_is_started_again_and_gated_again(make):
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        control.running = None  # a clean exit: launchd leaves it down
        await wait_until(lambda: control.starts == 2)
        assert supervisor.state is GatewayState.STARTING
        assert not supervisor.may_serve(1, "text")
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert ("host_exited", {}) in alerts.raised
    assert supervisor.gated_process == "process-2"


async def test_a_new_gateway_process_is_gated_before_its_first_heartbeat(make):
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        await gate(supervisor)
        control.running = "process-crashed-and-restarted"  # launchd brought it back within a second
        await wait_until(lambda: supervisor.state is GatewayState.STARTING)
        assert supervisor.reason == "new_process"
        assert not supervisor.may_serve(1, "text")
    assert alerts.raised == []


async def test_a_gateway_core_stopped_stays_down_until_resume(make):
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=managed(first_heartbeat=0.2))
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.1)
        assert (control.starts, control.stops) == (1, 1)  # stopped for good: no restart, no host_exited
        supervisor.resume()
        await wait_until(lambda: control.starts == 2)
        await gate(supervisor)
    assert [name for name, _ in alerts.raised] == ["host_failed"]


async def test_a_gateway_that_exits_while_paused_comes_back_paused(make):
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=managed())
    async with running(supervisor):
        for boot in ("boot-aaaaaaaa", "boot-bbbbbbbb", "boot-cccccccc"):
            await gate(supervisor, boot=boot)
            control.running = None  # a clean exit: launchd leaves it down
            await wait_until(lambda: control.running is not None or supervisor.state is GatewayState.STOPPED)
    assert supervisor.state is GatewayState.STOPPED
    assert supervisor.reason == "exited_repeatedly"
    assert [name for name, _ in alerts.raised] == ["host_exited", "host_exited", "host_failed"]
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
        assert supervisor.may_serve(supervisor.model_probe_id, "model_probe")
        assert not supervisor.may_serve(1, "text")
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
    control = FakeControl(managed=True)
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


async def test_a_login_during_the_start_gate_restarts_quietly(make):
    """The gate fails because login stopped the gateway under it: that is no failure of the gateway."""
    control = FakeControl(managed=True)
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


# ---- repair step 1 (spec 9.4, acceptance 24) ------------------------------------------------------------------------


def repairing(**changes):
    return managed(**({"first_heartbeat": 0.2, "repair_delay": 0.05} | changes))


async def test_a_stopped_gateway_is_repaired_and_the_owner_hears_it_worked(make):
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 2)
        assert supervisor.reason == "repair"
        await gate(supervisor)
    assert alerts.raised == [("host_failed", {"reason": "no_heartbeat"}), ("repair_done", {"reason": "no_heartbeat"})]


async def test_repair_gives_up_after_its_attempts(make):
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(control=control, timing=repairing(hold_after=1.0, hold_repair_after=0.1))
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.HOLD)
        await wait_until(lambda: control.starts == 2)
        assert control.stops >= 1
        await gate(supervisor, boot="boot-bbbbbbbb")
    assert ("repair_done", {"reason": "silent"}) in alerts.raised


async def test_a_refused_model_token_is_not_repaired(make):
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
    supervisor, _, _ = make(control=control, timing=repairing(repair_delay=0.2))
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        supervisor.pause()
        await asyncio.sleep(0.4)
        assert control.starts == 1


async def test_an_external_gateway_is_not_repaired(make):
    control = FakeControl()
    supervisor, _, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.3)
        assert control.starts == 0
        assert supervisor.state is GatewayState.STOPPED


async def test_a_gateway_that_keeps_exiting_is_repaired_once_the_delay_passed(make):
    control = FakeControl(managed=True)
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
    assert alerts.raised[-1] == ("repair_done", {"reason": "exited_repeatedly"})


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
    """Final review C1."""
    control = SlowStop(managed=True)
    supervisor, _, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: control.stops == 1 and supervisor.state is GatewayState.STOPPED)
        control.stopping = False
        await wait_until(lambda: control.stopping)  # the repair's stop is under way
        supervisor.pause()
        control.release.set()
        await asyncio.sleep(0.3)
        assert (supervisor.state, supervisor.reason) == (GatewayState.HOLD, "paused")
        assert control.starts == 1


async def test_a_login_holds_off_repair_and_a_missing_token_is_not_repaired(make):
    """Final review I1: host login holds OpenClaw's state; a missing token needs the owner, not a restart."""
    control = FakeControl(managed=True)
    # A repair 0.5 s after the stop: time to mark the login busy first, also on a slow CI runner (a 50 ms delay let
    # the repair start before the login was marked, 2026-12-09).
    supervisor, _, _ = make(control=control, timing=repairing(repair_delay=0.5))
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        control.login = "busy"
        await asyncio.sleep(0.8)  # past the repair's delay: the busy login held it off
        assert control.starts == 1
        control.login = None
        await wait_until(lambda: control.starts == 2)
    control = FakeControl(managed=True, start="no model token: run klepa host login")
    supervisor, _, _ = make(control=control, timing=repairing())
    async with running(supervisor):
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.3)
        assert control.starts == 1


async def test_a_new_failure_waits_its_own_delay(make):
    """Final review I2: held for silence, then stopped by a bad heartbeat: the stop's delay counts from the stop."""
    control = FakeControl(managed=True)
    supervisor, _, _ = make(control=control, timing=repairing(hold_after=0.3, hold_repair_after=0.4, repair_delay=1.0))
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: supervisor.state is GatewayState.HOLD)
        await asyncio.sleep(0.2)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL | {"plugin_sha256": "xyz"})
        await wait_until(lambda: supervisor.state is GatewayState.STOPPED)
        await asyncio.sleep(0.6)
        assert control.starts == 1
        await wait_until(lambda: control.starts == 2)


async def test_after_giving_up_a_recovery_arms_repair_again_without_a_false_report(make):
    """Final review I3 and M1."""
    control = FakeControl(managed=True)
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

    supervisor, alerts, _ = make(control=FakeControl(managed=True), timing=repairing(repair_attempts=2))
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
    control = FakeControl(managed=True)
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


class FakeChannel:
    """Channel mode's gate on the family bot's token (host/channel.py), as the supervisor drives it."""

    def __init__(self, *, closes=True):
        self.is_open = False
        self.opens = 0
        self.closes = 0
        self.scrubs = 0
        self.close_answer = closes
        self.open_answer = True
        self.stuck_open = False  # a failed start whose stop nobody confirmed: still open, as far as Core knows
        self.status = True
        self.quiet = False

    def scrub(self):
        self.scrubs += 1

    async def open(self):
        self.opens += 1
        self.is_open = self.open_answer or self.stuck_open
        return self.open_answer

    async def close(self):
        self.closes += 1
        self.is_open = False
        return self.close_answer

    async def running(self):
        return self.status


async def test_channel_mode_closes_the_channel_at_cores_start(make):
    channel = FakeChannel()
    supervisor, _, _ = make(channel=channel)
    async with running(supervisor):
        await wait_until(lambda: channel.closes == 1)
    assert channel.opens == 0


async def test_channel_opens_on_running_and_closes_when_the_heartbeat_goes_stale(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, _, _ = make(mono=mono, channel=channel)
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


async def test_a_channel_lost_while_paused_keeps_the_pause(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, _, _ = make(mono=mono, channel=channel)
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


async def test_channel_mode_watches_the_channel_instead_of_the_polls(make):
    mono = Clock(1000.0)
    channel = FakeChannel()
    supervisor, alerts, _ = make(mono=mono, channel=channel, timing=HostTiming(tick=0.01, not_polling=300))
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
        for _ in range(4):  # six minutes without a poll of the fake API: no alarm in channel mode
            mono.advance(100)
            supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
            await asyncio.sleep(0.03)
        assert ("host_not_polling", {}) not in alerts.raised
        channel.status = False  # the channel stopped by itself
        mono.advance(31)
        supervisor.on_heartbeat("boot-aaaaaaaa", FULL)
        await wait_until(lambda: supervisor.state is GatewayState.STARTING)
        assert supervisor.reason == "channel_lost"
        assert not channel.is_open


class AgentProbes:
    """The agent RPC as the channel-mode gate uses it: it records each probe's session and answers as told."""

    def __init__(self, answer=None, model_error=None):
        self.keys = []
        self.forgotten = []
        self.answer = answer
        self.model_error = model_error  # how `gateway call agent` fails when the model refused the run
        self.hold = asyncio.Event()

    async def run(self, key, budget):
        self.keys.append(key)
        if self.model_error is not None and ":klepa-modelprobe:" in key:
            raise HostRuntimeError(self.model_error)
        if self.answer is None:
            await self.hold.wait()  # the run lasts until the turn ends
        return self.answer

    async def forget(self, key):
        self.forgotten.append(key)


async def test_channel_mode_probes_through_the_agent_rpc_never_the_fake_api(make):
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


# OpenClaw 2026.12.16's answer to the agent RPC when the provider refused the token, as a live gateway printed it
REFUSED_TOKEN = (
    'openclaw gateway call agent --params {"message": "Klepa start check: answer with one word."} --expect-final '
    '--timeout 150000 failed: {\n  "ok": false,\n  "error": {\n    "type": "gateway_request_error",\n    '
    '"code": "UNAVAILABLE",\n    "message": "\u26a0\ufe0f Couldn\'t sign in to the AI service. Sign in again under '
    'Models in the OpenClaw app or run `openclaw configure`. | 401",\n    "retryable": false\n  }\n}'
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
        "openclaw gateway call agent did not run: timed out after 75 seconds",
        REFUSED_TOKEN.replace("| 401", "| 1006"),
    ],
)
def test_a_channel_model_probes_failure_without_a_status_is_silence(error):
    assert module._model_outcome({"error": error}) == "silent"


async def test_a_model_probe_rpc_that_fails_otherwise_is_asked_again(make):
    """Not every failed run is a refused token: a provider error without one is asked again, and then the host runs
    with the owner told the provider refuses, as in fake_api mode."""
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
    probes = AgentProbes(model_error="openclaw gateway call agent did not run: timed out after 75 seconds")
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


async def test_an_unconfirmed_stop_at_cores_start_restarts_the_gateway_quietly(make):
    # At Core's start the gateway is often not running yet, so nobody confirms the stop (live run of 1b-1): one that
    # outlived Core may still hold the token in memory, so it is stopped, and started again, without an alarm.
    channel = FakeChannel(closes=False)
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
    supervisor, alerts, _ = make(channel=channel, control=control, timing=managed())
    async with running(supervisor):
        await wait_until(lambda: control.starts == 1)
    assert (channel.scrubs, channel.closes, control.stops) == (2, 0, 0)  # at the start, and at the stop
    assert alerts.raised == []


async def test_a_gateway_that_died_needs_no_confirmed_stop(make):
    # review I2: the token died with the process, and the launcher deletes the file before the next one
    mono = Clock(1000.0)
    channel = FakeChannel(closes=False)
    control = FakeControl(managed=True)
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
        for _ in range(4):
            mono.advance(400)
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
    supervisor, _, _ = make(channel=channel)
    async with running(supervisor):
        await gate(supervisor)
        await wait_until(lambda: channel.is_open)
    assert not channel.is_open
    assert channel.closes == 2  # at the start, and at the stop


async def test_a_failed_start_in_a_new_process_is_never_taken_for_a_gone_gateway(make):
    # re-review of 1b-1: the process is the one of the latest start, not of an earlier, crashed one
    mono = Clock(1000.0)
    channel = FakeChannel(closes=False)
    control = FakeControl(managed=True)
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


# ---- 1b-7b-3 (#322): the gate is quiet, and Core may peek at the System tab, only once nothing polls ----
async def test_with_no_gateway_at_cores_start_the_channel_is_quiet(make):
    channel = FakeChannel()
    channel.quiet = False
    control = FakeControl(managed=True)
    supervisor, _, _ = make(control=control, timing=managed(), channel=channel)
    async with running(supervisor):
        await wait_until(lambda: channel.scrubs >= 1)
        assert channel.quiet is True
    assert channel.closes == 0  # nothing to close: no gateway held the token


async def test_a_channel_whose_gateway_is_gone_is_quiet(make):
    channel = FakeChannel(closes=False)  # a stop nobody confirms
    channel.quiet = False
    channel.is_open = True
    control = FakeControl(managed=True)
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
    control = FakeControl(managed=True)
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
