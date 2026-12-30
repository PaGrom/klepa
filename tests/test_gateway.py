import json
import os
import plistlib
import stat
import subprocess
import time
from pathlib import Path

import pytest
from aiohttp import web

from helpers import free_port
from klepa_core.host import gateway as gw
from klepa_core.host import runtime as rt
from klepa_core.host.reference import BRAVE_KEY_PROVIDER, HostLayout
from klepa_core.host.supervisor import GatewayUnknown
from klepa_core.instance import GENERIC_COMMAND

PRINT_RUNNING = """gui/501/klepa.gateway = {
\tactive count = 1
\tpath = /data/host/klepa.gateway.plist
\tstate = running
\tprogram = /runtime/node
\truns = 3
\tpid = 4242
\tlast exit code = 0
\tendpoints = {
\t\tstate = active
\t\tpid = 1
\t}
}
"""
PRINT_EXITED = PRINT_RUNNING.replace("\tstate = running", "\tstate = not running").replace("\tpid = 4242\n", "")


def done(argv, code=0, out="", err=""):
    return subprocess.CompletedProcess(argv, code, out, err)


def test_launchctl_print_is_read_from_the_agents_own_lines():
    state = gw.parse_print(done([], 0, PRINT_RUNNING))
    expected = gw.AgentState(loaded=True, process=gw.GatewayProcess(4242, 3), last_exit=0, runs=3, state="running")
    assert state == expected
    exited = gw.AgentState(loaded=True, last_exit=0, runs=3, state="not running")
    assert gw.parse_print(done([], 0, PRINT_EXITED)) == exited
    killed = PRINT_EXITED.replace("\tlast exit code = 0\n", "\tlast terminating signal = Killed: 9\n")
    assert gw.parse_print(done([], 0, killed)).crashed
    missing = done([], 113, "", 'Could not find service "klepa.gateway" in domain for user gui: 501')
    assert gw.parse_print(missing) == gw.AgentState(loaded=False)


@pytest.mark.parametrize(
    "answer",
    [done([], 5, "", "Input/output error"), done([], 0, PRINT_RUNNING.replace("\tpid = 4242\n", ""))],
)
def test_an_unclear_launchd_answer_is_unknown_never_a_stopped_gateway(answer):
    with pytest.raises(GatewayUnknown):
        gw.parse_print(answer)


class FakeLaunchd:
    """launchctl as Core uses it, for one agent."""

    def __init__(self, *, refuse_bootstrap: int = 0) -> None:
        self.loaded = False
        self.runs = 0
        self.refuse = refuse_bootstrap
        self.calls: list[list[str]] = []
        self.plists: list[dict] = []

    def __call__(self, argv, **kwargs):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        verb = argv[1]
        if verb == "print":
            if not self.loaded:
                return done(argv, 113, "", "Could not find service")
            return done(argv, 0, PRINT_RUNNING.replace("runs = 3", f"runs = {self.runs}"))
        if verb == "bootstrap":
            if self.refuse:
                self.refuse -= 1
                return done(argv, 5, "", "Bootstrap failed: 5: Input/output error")
            self.plists.append(plistlib.loads(Path(argv[3]).read_bytes()))
            self.loaded, self.runs = True, self.runs + 1
            return done(argv)
        if verb == "bootout":
            self.loaded = False
            return done(argv)
        raise AssertionError(argv)

    def verbs(self):
        return [call[1] for call in self.calls if call[1] != "print"]


@pytest.fixture
def setup(tmp_path):
    runtime = rt.Runtime(tmp_path / "runtime")
    runtime.openclaw_entry.parent.mkdir(parents=True)
    runtime.openclaw_entry.write_text("// openclaw\n")
    layout = HostLayout(runtime_dir=runtime.root, host_dir=tmp_path / "data" / "host")
    layout.host_dir.parent.mkdir(mode=0o700)
    reference = {"gateway.port": 19300, "gateway.reload.mode": "off"}
    return runtime, layout, reference


def control(setup, launchd, *, validate=None, port=19300, ready_seconds=2.0, token=True, **names):
    runtime, layout, reference = setup
    gateway = gw.LaunchdGateway(
        runtime,
        layout,
        dict(reference),
        port,
        channel_token=layout.host_dir.parent / "keys" / "channel-bot.token",
        run=launchd,
        uid=501,
        ready_seconds=ready_seconds,
        validate=validate or (lambda: None),
        model_access=lambda: token,
        **names,
    )
    gateway.retry_seconds = 0.0
    return gateway


def test_preparing_writes_private_files_and_says_when_they_changed(setup):
    runtime, layout, reference = setup
    assert gw.prepare_host(runtime, layout, reference) is True
    token = layout.gateway_token.read_bytes()
    assert len(token) == 64
    for path in (layout.host_dir, layout.state_dir, layout.workspace, layout.logs_dir):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE(layout.config_path.stat().st_mode) == 0o600
    assert json.loads(layout.config_path.read_text()) == {"gateway": {"port": 19300, "reload": {"mode": "off"}}}
    assert gw.prepare_host(runtime, layout, reference) is False
    assert layout.gateway_token.read_bytes() == token  # made once
    assert gw.prepare_host(runtime, layout, reference | {"gateway.port": 19400}) is True
    (runtime.adapter_dir / "index.ts").write_text("// someone else's code\n")
    assert gw.prepare_host(runtime, layout, reference | {"gateway.port": 19400}) is True
    assert (runtime.adapter_dir / "index.ts").read_bytes() == rt.packaged("adapter", "index.ts").read_bytes()


def test_a_pending_first_run_of_openclaw_is_removed_and_nothing_else(setup):
    """An OpenClaw that ran before stage 2 seeded its first-run ritual: while BOOTSTRAP.md is in the workspace, the
    system prompt of every turn tells the model to follow it before it answers. Its other files are injected nowhere
    (contextInjection "never") and stay."""
    runtime, layout, reference = setup
    gw.prepare_host(runtime, layout, reference)
    (layout.workspace / "BOOTSTRAP.md").write_text("# Hello. Who am I?\n")
    (layout.workspace / "SOUL.md").write_text("# Soul\n")
    gw.prepare_host(runtime, layout, reference)
    assert not (layout.workspace / "BOOTSTRAP.md").exists()
    assert (layout.workspace / "SOUL.md").exists()


def agents_of(layout, *names):
    from klepa_core.host.reference import agent_workspace

    return {"agents.entries": {name: {"workspace": str(agent_workspace(layout, name))} for name in names}}


def test_no_agents_workspace_is_ever_empty_for_openclaw(setup):
    """#969: OpenClaw runs no turn in a workspace it finds empty within a day of having seen something in it, and the
    person reads nothing. A folder in it is enough. What is there stays."""
    runtime, layout, reference = setup
    reference |= agents_of(layout, "main", "m1", "m2")
    m1, m2 = (layout.host_dir / f"workspace-{agent}" for agent in ("m1", "m2"))
    gw.prepare_host(runtime, layout, reference)
    for workspace in (layout.workspace, m1, m2):
        assert [path.name for path in workspace.iterdir()] == ["memory"]
        assert stat.S_IMODE(workspace.stat().st_mode) == stat.S_IMODE((workspace / "memory").stat().st_mode) == 0o700
    (m1 / "memory" / "2026-12-25.md").write_text("- a note\n")
    m2.chmod(0o755)  # as OpenClaw may have made it: no reason to start no gateway
    (m2 / "memory").rmdir()
    gw.prepare_host(runtime, layout, reference)
    assert (m1 / "memory" / "2026-12-25.md").read_text() == "- a note\n"
    assert (m2 / "memory").is_dir()


@pytest.mark.parametrize("wrong", ["a link", "a file", "a broken link inside", "a closed folder"])
def test_a_workspace_that_cannot_be_mended_keeps_nobody_else_waiting(setup, tmp_path, wrong):
    """The gateway starts for everybody; nothing is made behind a link."""
    runtime, layout, reference = setup
    reference |= agents_of(layout, "m1", "m2")
    m1, m2 = (layout.host_dir / f"workspace-{agent}" for agent in ("m1", "m2"))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    gw.ensure_private_dir(layout.host_dir)
    if wrong == "a link":
        m1.symlink_to(elsewhere)
    elif wrong == "a file":
        m1.write_text("")
    else:
        m1.mkdir()
        if wrong == "a broken link inside":
            (m1 / "memory").symlink_to(elsewhere / "gone")
        else:
            m1.chmod(0o500)
    warnings: list[str] = []
    gw.prepare_host(runtime, layout, reference, exclude=lambda path: None, warn=warnings.append)
    assert len(warnings) == (0 if wrong == "a broken link inside" else 1), warnings
    assert all("m1" in line for line in warnings)
    assert (m2 / "memory").is_dir()
    assert list(elsewhere.iterdir()) == []
    if wrong == "a closed folder":
        m1.chmod(0o700)


async def test_start_loads_the_agent_with_the_spec_settings(setup):
    launchd = FakeLaunchd()
    gateway = control(setup, launchd)
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap"]
    plist = launchd.plists[0]
    assert plist["Label"] == "klepa.gateway"
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["EnvironmentVariables"]["OPENCLAW_NO_RESPAWN"] == "1"
    assert plist["ProgramArguments"][-2:] == ["gateway", "run"]
    assert gateway.plist_path.parent == setup[1].host_dir  # not in ~/Library/LaunchAgents: only Core starts it
    assert await gateway.process() == gw.GatewayProcess(4242, 1)


async def test_a_running_gateway_with_current_files_is_left_alone(setup):
    launchd = FakeLaunchd()
    gateway = control(setup, launchd)
    await gateway.start()
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap"]
    gateway.reference["gateway.reload.mode"] = "hybrid"  # Core's table changed: the gateway must run the new one
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap", "bootout", "bootstrap"]
    moved = rt.Runtime(setup[0].root.parent / "runtime-new")  # a new Node or OpenClaw: the agent must name it
    moved.openclaw_entry.parent.mkdir(parents=True)
    moved.openclaw_entry.write_text("// openclaw\n")
    gateway.runtime = moved
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap", "bootout", "bootstrap", "bootout", "bootstrap"]


async def test_a_core_whose_tools_changed_restarts_the_gateway(setup):
    """Seen live, 2026-12-11: after an upgrade that changed a tool's fields, the gateway kept the tool list it read at
    its own start and refused every call by the old fields. Core's tools are part of what the gateway runs."""
    launchd = FakeLaunchd()
    tools = [b'[{"name": "remind"}]']
    gateway = control(setup, launchd)
    gateway.tools = lambda: tools[0]
    assert await gateway.start() is None
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap"]
    tools[0] = b'[{"name": "remind", "inputSchema": {}}]'  # a new Core with a tool changed
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap", "bootout", "bootstrap"]


async def test_another_search_key_restarts_the_gateway_only_while_search_is_on(setup, tmp_path):
    """#1238: the gateway reads the key once, so a new one would wait for the next start of its own."""
    runtime, layout, reference = setup
    key = tmp_path / "brave.key"
    key.write_text("one")
    provider = {"source": "file", "path": str(key), "mode": "singleValue"}
    on = (runtime, layout, reference | {f"secrets.providers.{BRAVE_KEY_PROVIDER}": provider})
    launchd = FakeLaunchd()
    for _ in range(2):
        assert await control(on, launchd).start() is None
    assert launchd.verbs() == ["bootstrap"]
    key.write_text("two")
    assert await control(on, launchd).start() is None
    assert launchd.verbs() == ["bootstrap", "bootout", "bootstrap"]
    assert await control(setup, launchd).start() is None  # search is off
    key.write_text("three")
    count = len(launchd.verbs())
    assert await control(setup, launchd).start() is None
    assert len(launchd.verbs()) == count


def test_the_gateways_digest_holds_cores_own_tools(setup):
    """What /v1/tools serves and what the digest holds come from one list (the review's M3)."""
    from klepa_core.host.round_tools import ROUND_TOOLS
    from klepa_core.host.tools import TOOLS, specs

    assert json.loads(control(setup, FakeLaunchd()).tools()) == json.loads(json.dumps(specs([*TOOLS, *ROUND_TOOLS])))
    assert [tool["name"] for tool in specs()] == [tool.name for tool in TOOLS]


async def test_files_changed_behind_cores_back_are_loaded_at_the_next_start(setup):
    """`host install` rewrites the gateway's files while it runs; the next start of Core must load them, not keep
    the old gateway, whose heartbeat would fail the new checks."""
    runtime, layout, reference = setup
    launchd = FakeLaunchd()
    await control(setup, launchd).start()
    changed = reference | {"gateway.reload.mode": "hybrid"}
    gw.prepare_host(runtime, layout, changed)  # what host install does
    assert await control((runtime, layout, changed), launchd).start() is None  # a new Core with the new table
    assert launchd.verbs() == ["bootstrap", "bootout", "bootstrap"]


async def test_a_config_openclaw_refuses_is_never_started(setup):
    def refuse():
        raise rt.HostRuntimeError("OpenClaw refuses the rendered config: tools.profile")

    launchd = FakeLaunchd()
    assert (await control(setup, launchd, validate=refuse).start()).startswith("config: OpenClaw refuses")
    assert launchd.verbs() == []


async def test_a_missing_runtime_is_named(setup):
    runtime, _, _ = setup
    runtime.openclaw_entry.unlink()
    launchd = FakeLaunchd()
    assert "host install" in await control(setup, launchd).start()
    assert launchd.verbs() == []


async def test_bootstrap_is_tried_again_and_then_reported(setup):
    launchd = FakeLaunchd(refuse_bootstrap=2)
    assert await control(setup, launchd).start() is None
    assert launchd.verbs() == ["bootstrap"] * 3
    launchd = FakeLaunchd(refuse_bootstrap=99)
    assert (await control(setup, launchd).start()).startswith("launchctl bootstrap: Bootstrap failed: 5")


async def test_a_digest_that_cannot_be_written_leaves_the_loaded_gateway_running(setup, monkeypatch):
    """A full disk right after the load: the gateway runs Core's current files, so the start succeeded. Without the
    digest the next start of Core loads them once more."""
    launchd = FakeLaunchd()
    gateway = control(setup, launchd)
    write = rt.write_private

    def full_disk(path, data):
        if path == gateway.applied_path:
            raise OSError(28, "No space left on device")
        write(path, data)

    monkeypatch.setattr(rt, "write_private", full_disk)
    assert await gateway.start() is None
    assert launchd.verbs() == ["bootstrap"]
    assert not gateway.applied_path.exists()


async def test_a_gateway_folder_others_may_read_is_a_failed_start(setup):
    _, layout, _ = setup
    layout.host_dir.mkdir(mode=0o700)
    layout.state_dir.mkdir()
    layout.state_dir.chmod(0o755)
    launchd = FakeLaunchd()
    problem = await control(setup, launchd).start()
    assert problem is not None
    assert problem.startswith("config: ")
    assert "must be mode 0700 (is 755)" in problem
    assert launchd.verbs() == []


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["launchctl"], 60), OSError(35, "Resource unavailable")])
async def test_a_launchctl_that_hangs_or_cannot_run_is_an_unknown_answer(setup, failure):
    def broken(argv, **kwargs):
        raise failure

    with pytest.raises(GatewayUnknown):
        await control(setup, broken).process()


async def test_stop_unloads_the_agent(setup):
    launchd = FakeLaunchd()
    gateway = control(setup, launchd)
    await gateway.start()
    await gateway.stop()
    assert launchd.verbs()[-1] == "bootout"
    assert await gateway.process() is None


def log_line(*parts):
    record = {str(i): part for i, part in enumerate(parts)}
    record["_meta"] = {"logLevelName": "WARN"}
    return json.dumps(record) + "\n"


def test_a_refused_hook_registration_is_found_in_the_log_since_the_last_start(tmp_path):
    log = tmp_path / "gateway.log"
    blocked = (
        '[plugins] typed hook "before_agent_run" blocked because non-bundled plugins must set '
        "plugins.entries.klepa-adapter.hooks.allowConversationAccess=true (plugin=klepa-adapter, source=/x/index.ts)"
    )
    assert gw.hook_problem(log) is None  # no log yet
    log.write_text(
        log_line('{"subsystem":"gateway"}', "loading configuration…") + log_line('{"subsystem":"plugins"}', blocked)
    )
    assert gw.hook_problem(log) == 'typed hook "before_agent_run" blocked'
    with log.open("a") as handle:
        handle.write(log_line('{"subsystem":"gateway"}', "loading configuration…"))
        handle.write(log_line('{"subsystem":"gateway"}', "gateway ready"))
    assert gw.hook_problem(log) is None  # that was the previous start
    with log.open("a") as handle:
        handle.write(log_line('{"subsystem":"plugins"}', 'typed hook "x" blocked (plugin=someone-else, source=/y)'))
    assert gw.hook_problem(log) is None  # another plugin's problem
    with log.open("a") as handle:
        handle.write(log_line("{}", 'unknown typed hook "before_dispach" ignored (plugin=klepa-adapter, source=/x)'))
    assert gw.hook_problem(log) == "unknown typed hook"


async def health_server(port, startup):
    async def startupz(request):
        return web.json_response({"status": startup}, status=200 if startup == "started" else 503)

    async def readyz(request):  # it waits for the Telegram channel, which starts only after the gate (live, 1b-1)
        return web.json_response({"ready": False}, status=503)

    app = web.Application()
    app.router.add_get("/startupz", startupz)
    app.router.add_get("/readyz", readyz)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


@pytest.mark.parametrize(("startup", "problem"), [("started", None), ("starting", "startupz")])
async def test_ready_asks_startupz_and_never_waits_for_the_stopped_channel(setup, startup, problem):
    port = free_port()
    runner = await health_server(port, startup)
    try:
        assert await control(setup, FakeLaunchd(), port=port, ready_seconds=0.6).ready() == problem
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(("startup", "up"), [("started", True), ("starting", False), (None, False)])
async def test_one_look_says_whether_the_gateway_has_started(setup, startup, up):
    port = free_port()
    runner = await health_server(port, startup) if startup else None  # None: nothing listens yet
    try:
        assert await control(setup, FakeLaunchd(), port=port).started() is up
    finally:
        if runner is not None:
            await runner.cleanup()


@pytest.mark.parametrize(("startup", "problem"), [("started", None), ("starting", "startupz")])
async def test_ready_takes_no_longer_than_it_is_given_and_asks_at_least_once(setup, startup, problem):
    port = free_port()
    runner = await health_server(port, startup)
    try:
        began = time.monotonic()
        assert await control(setup, FakeLaunchd(), port=port, ready_seconds=30).ready(0.0) == problem
        assert time.monotonic() - began < 5
    finally:
        await runner.cleanup()


async def test_ready_reports_a_hook_openclaw_refused(setup):
    _, layout, _ = setup
    layout.logs_dir.mkdir(parents=True)
    layout.gateway_log.write_text(
        log_line("{}", "loading configuration…")
        + log_line("{}", 'typed hook "before_prompt_build" blocked by x (plugin=klepa-adapter, source=/x)')
    )
    port = free_port()
    runner = await health_server(port, "started")
    try:
        assert await control(setup, FakeLaunchd(), port=port).ready() == 'typed hook "before_prompt_build" blocked'
    finally:
        await runner.cleanup()


def test_unknown_launchctl_answers_do_not_crash_the_parser():
    odd = "gui/501/klepa.gateway = {\n\tpid = abc\n\truns = many\n\tlast exit code = (never exited)\n}\n"
    assert gw.parse_print(done([], 0, odd)) == gw.AgentState(loaded=True)


async def test_a_crashed_gateway_is_a_new_process_and_a_clean_exit_is_none(setup):
    class Printer:
        def __init__(self, text):
            self.text = text

        def __call__(self, argv, **kwargs):
            return done(argv, 0, self.text)

    killed = PRINT_EXITED.replace("\tlast exit code = 0\n", "\tlast terminating signal = Killed: 9\n")
    assert await control(setup, Printer(killed)).process() == gw.GatewayProcess(0, 3)
    failed = PRINT_EXITED.replace("last exit code = 0", "last exit code = 1")
    assert await control(setup, Printer(failed)).process() == gw.GatewayProcess(0, 3)
    assert await control(setup, Printer(PRINT_EXITED)).process() is None


async def test_ready_names_a_missing_model_token(setup):
    port = free_port()
    runner = await health_server(port, "started")
    try:
        problem = await control(setup, FakeLaunchd(), port=port, token=False).ready()
    finally:
        await runner.cleanup()
    assert problem == f"no model token: run {GENERIC_COMMAND} host login --config <config>"


def test_preparing_keeps_the_folder_out_of_time_machine_every_time(setup):
    runtime, layout, reference = setup
    excluded: list[Path] = []
    warnings: list[str] = []

    def exclude(path):
        excluded.append(path)
        return "tmutil refused"

    for _ in range(2):
        gw.prepare_host(runtime, layout, reference, exclude=exclude, warn=warnings.append)
    assert excluded == [layout.host_dir, layout.host_dir]
    assert warnings == ["the gateway's folder is not excluded from Time Machine: tmutil refused"] * 2
    assert stat.S_IMODE(layout.home.stat().st_mode) == 0o700


async def test_a_token_that_cannot_be_read_while_the_gateway_runs_does_not_stop_it(setup):
    port = free_port()
    runner = await health_server(port, "started")
    try:
        assert await control(setup, FakeLaunchd(), port=port, token=None).ready() is None
    finally:
        await runner.cleanup()


async def test_the_model_token_is_checked_before_the_gateway_starts(setup):
    """While the gateway is down its state is free to read: a missing token is named before launchd loads it."""
    launchd = FakeLaunchd()
    problem = await control(setup, launchd, token=False).start()
    assert problem == f"no model token: run {GENERIC_COMMAND} host login --config <config>"
    assert not any(call[1] == "bootstrap" for call in launchd.calls)


@pytest.mark.parametrize("version", ["2026.9.4\n", None])
async def test_a_state_an_older_openclaw_left_is_never_started(setup, version):
    """The new OpenClaw refuses readiness on a state it has not migrated: Core names the command, never a silent
    no_heartbeat."""
    layout = setup[1]
    for folder in (layout.host_dir, layout.state_dir, layout.state_dir / "agents"):
        folder.mkdir(mode=0o700)
    if version is not None:
        (layout.host_dir / "state.version").write_text(version)
    launchd = FakeLaunchd()
    problem = await control(setup, launchd).start()
    assert problem is not None
    assert "host install" in problem
    assert rt.OPENCLAW_VERSION in problem
    assert not any(call[1] == "bootstrap" for call in launchd.calls)


async def test_a_state_made_ready_for_this_openclaw_is_started(setup):
    layout = setup[1]
    for folder in (layout.host_dir, layout.state_dir, layout.state_dir / "agents"):
        folder.mkdir(mode=0o700)
    (layout.host_dir / "state.version").write_text(rt.OPENCLAW_VERSION + "\n")
    launchd = FakeLaunchd()
    assert await control(setup, launchd).start() is None
    assert any(call[1] == "bootstrap" for call in launchd.calls)


def test_a_slow_login_still_leaves_a_mark_core_honours(setup):
    """Login may take its 60 s of paste retries and 60 s of listing after it stopped the gateway: the mark counts
    from the end of login, not from the stop, or Core would take the stopped gateway for a failed one (issue #90)."""
    layout = setup[1]
    layout.host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    gateway = control(setup, FakeLaunchd())
    with gw.login_lock(layout) as mark:
        mark.stopped()
        long_ago = time.time() - gw.LOGIN_SECONDS - 30
        os.utime(layout.login_mark, (long_ago, long_ago))  # the stop was long before the end of login
    assert gateway.login_state() == "stopped"


def test_the_login_mark_says_busy_while_login_holds_it_then_stopped_once(setup):
    layout = setup[1]
    layout.host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    gateway = control(setup, FakeLaunchd())
    assert gateway.login_state() is None
    with gw.login_lock(layout) as mark:
        assert gateway.login_state() == "busy"
        mark.stopped()
        assert gateway.login_state() == "busy"  # stopped, but login has not finished
    assert gateway.login_state() == "stopped"
    assert gateway.login_state() is None  # read once
    assert not layout.login_mark.exists()
    with gw.login_lock(layout):
        pass  # login that stopped nothing leaves no mark
    assert gateway.login_state() is None
    layout.login_mark.write_text("stopped\n")
    old = time.time() - gw.LOGIN_SECONDS - 5
    os.utime(layout.login_mark, (old, old))
    assert gateway.login_state() is None  # a stale mark explains nothing
    assert not layout.login_mark.exists()


def test_a_named_layout_names_the_gateway_agent(tmp_path):
    from klepa_core.host.reference import HostLayout

    runtime = rt.Runtime(tmp_path / "rt")
    named = HostLayout(runtime_dir=tmp_path / "rt", host_dir=tmp_path / "host", label="klepa.family.gateway")
    assert gw.plist_for(runtime, named, tmp_path / "bot.token")["Label"] == "klepa.family.gateway"
    assert HostLayout(runtime_dir=tmp_path / "rt", host_dir=tmp_path / "host").label == "klepa.gateway"


def test_the_channel_launcher_deletes_the_token_before_exec(tmp_path):
    import subprocess

    from klepa_core.host.reference import HostLayout

    runtime = rt.Runtime(tmp_path / "rt")
    layout = HostLayout(runtime_dir=tmp_path / "rt", host_dir=tmp_path / "host")
    token = tmp_path / "keys" / "channel-bot.token"
    argv = gw.plist_for(runtime, layout, channel_token=token)["ProgramArguments"]
    assert argv[:4] == ["/bin/sh", "-c", 'rm -f -- "$0"; exec "$@"', str(token)]
    assert argv[4:] == rt.openclaw_argv(runtime, "gateway", "run")
    token.parent.mkdir()
    token.write_text("secret")
    subprocess.run([*argv[:4], "/usr/bin/true"], check=True)  # the same line, with a harmless program
    assert not token.exists()


def test_the_gateway_environment_never_carries_a_bot_token(tmp_path):
    from klepa_core.host.reference import HostLayout

    env = rt.gateway_env(rt.Runtime(tmp_path / "rt"), HostLayout(runtime_dir=tmp_path / "rt", host_dir=tmp_path / "h"))
    assert not any("TOKEN" in name for name in env)


async def test_a_gateway_problem_names_the_installs_own_command_and_config(setup):
    """#242's final review I2: these problems reach the owner's Telegram; they must be ready to paste."""
    port = free_port()
    runner = await health_server(port, "started")
    try:
        gateway = control(setup, FakeLaunchd(), port=port, token=False, command="'/a b/klepa'", config="'/c d.toml'")
        problem = await gateway.ready()
    finally:
        await runner.cleanup()
    assert problem == "no model token: run '/a b/klepa' host login --config '/c d.toml'"
