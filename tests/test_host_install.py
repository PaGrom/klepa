import json
import os
import sqlite3
import stat
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from helpers import BASE_CONFIG, channel_host
from klepa_core import __main__ as cli
from klepa_core import db
from klepa_core.app import acquire_lock
from klepa_core.host import install as host
from klepa_core.host import reference
from klepa_core.host import runtime as rt
from klepa_core.host.peers import probe_peer, stand_in

TOKEN = "sk-ant-oat01-" + "x" * 80


@pytest.fixture
def cfg(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\nsocket = "{short_dir / "run" / "adapter.sock"}"\n'
        f'runtime_dir = "{tmp_path / "runtime"}"\negress_allow = ["api.anthropic.com:443"]\n'
    )
    return make_config(text=channel_host(BASE_CONFIG + section))


class FakeOpenClaw:
    """node, npm and OpenClaw's commands as the install needs them."""

    def __init__(
        self, runtime: rt.Runtime, *, profiles=("anthropic:klepa",), gateway_runs=False, paste=None, agents=1
    ) -> None:
        self.runtime = runtime
        self.agents = agents  # #539: with more than one agent, OpenClaw's token commands want an owner
        self.profiles = list(profiles)
        self.gateway_runs = gateway_runs
        self.paste = paste
        self.calls: list[tuple[list[str], dict | None, str | None]] = []
        self.owned = False  # OpenClaw 2026.10: a running gateway owns the state, and token commands refuse
        self.loaded = True  # whether launchd has Core's gateway agent to boot out
        self.busy = 0  # commands answered "busy" while another offline command holds the state
        self.claimed: str | None = None  # the state's manager, once claimed
        self.doctor = (0, "Upgraded agent database schema: v19 -> v27.\n")  # what `doctor --fix` exits and prints

    def __call__(self, argv, *, env=None, timeout=600.0, input=None):
        argv = [str(part) for part in argv]
        self.calls.append((argv, env, input))
        tail = argv[2:]
        if argv[:2] == [str(self.runtime.node), "--version"]:
            return subprocess.CompletedProcess(argv, 0, "v24.24.0\n", "")
        if argv[0] == str(self.runtime.npm):
            self.runtime.openclaw_entry.parent.mkdir(parents=True, exist_ok=True)
            self.runtime.openclaw_entry.write_text("// openclaw\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if tail == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, "OpenClaw 2026.12.16 (3a9d69d)\n", "")
        if "validate" in tail:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"valid": True, "warnings": []}), "")
        if "doctor" in tail:
            if self.owned:  # Doctor's repairs need the state, which a running gateway owns
                refusal = "operation requires exclusive offline state ownership. Inspect openclaw gateway status."
                return subprocess.CompletedProcess(argv, 1, "", refusal)
            return subprocess.CompletedProcess(argv, self.doctor[0], self.doctor[1], "")
        if "ownership" in tail:
            command = tail[tail.index("ownership") + 1]
            if command not in ("status", "claim"):  # OpenClaw knows only these two; `ownership --json` is refused
                refusal = {"ok": False, "error": {"message": f'OpenClaw does not recognize option "{command}".'}}
                return subprocess.CompletedProcess(argv, 0, json.dumps(refusal), "")
            if "claim" in tail:
                if self.owned:  # OpenClaw 2026.10 refuses a claim while a gateway runs
                    refusal = {"error": "Cannot claim shared-state ownership while a Gateway is running"}
                    return subprocess.CompletedProcess(argv, 1, json.dumps(refusal), "")
                self.claimed = "klepa-core"
            answer = {"status": "external", "ownership": {"managerId": self.claimed} if self.claimed else None}
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")
        if self.owned and ("list" in tail or "paste-token" in tail or "login" in tail):
            refusal = {
                "error": "operation requires exclusive offline state ownership. Inspect openclaw gateway status."
            }
            return subprocess.CompletedProcess(argv, 1, json.dumps(refusal), "")
        if self.agents > 1 and ("paste-token" in tail or "login" in tail) and "--agent" not in tail:
            refusal = "Multiple agents are configured, but the model command has no explicit owner. Pass --agent <id>."
            return subprocess.CompletedProcess(argv, 1, "", refusal)
        if self.busy and ("list" in tail or "paste-token" in tail):
            self.busy -= 1
            return subprocess.CompletedProcess(argv, 1, json.dumps({"error": "OpenClaw state database is busy"}), "")
        if "list" in tail:
            answer = {"profiles": [{"id": name, "type": "token"} for name in self.profiles]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")
        if "login" in tail:  # the device-code sign-in: OpenClaw prints a link and a code, then stores the profile
            if self.paste is not None:
                return subprocess.CompletedProcess(argv, 1, None, None)
            self.profiles.append(tail[tail.index("--profile-id") + 1])
            if (env or {}).get("OPENCLAW_CONFIG_READONLY") == "1":  # it saves, then fails to write the config
                return subprocess.CompletedProcess(argv, 1, None, None)
            return subprocess.CompletedProcess(argv, 0, None, None)
        if "paste-token" in tail:
            if self.paste is not None:
                return subprocess.CompletedProcess(argv, 1, "", self.paste)
            self.profiles.append("anthropic:klepa")  # the real command stores the token, then rewrites the config,
            if (env or {}).get("OPENCLAW_CONFIG_READONLY") == "1":  # which a read-only config refuses
                return subprocess.CompletedProcess(argv, 1, "", "Config is externally managed")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "models.authStatus" in tail:
            if not self.gateway_runs:
                return subprocess.CompletedProcess(argv, 1, "", "gateway closed (1006): connect ECONNREFUSED")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"providers": []}), "")
        if argv[0] == "launchctl":
            if argv[1] == "bootout" and self.loaded:
                self.owned = self.loaded = False  # the gateway is gone, and with it the state's owner
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 113, "", "Could not find service")
        raise AssertionError(argv)


def installed_node(runtime: rt.Runtime) -> None:
    runtime.node.parent.mkdir(parents=True)
    runtime.node.write_text("#!/bin/sh\n")


def test_install_prepares_everything_core_needs_to_start_the_gateway(cfg):
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime)
    excluded: list[Path] = []
    said: list[str] = []
    host.install(cfg, say=said.append, run=fake, exclude=lambda path: excluded.append(path))
    layout_dir = cfg.host_dir
    config = json.loads((layout_dir / "openclaw.json").read_text())
    assert config["channels"]["telegram"]["apiRoot"] == f"http://127.0.0.1:{cfg.bot_api_port}"  # the own server
    assert stat.S_IMODE((layout_dir / "openclaw.json").stat().st_mode) == 0o600
    assert cfg.host_token_path.exists()
    assert cfg.adapter_key_path.exists()
    assert runtime.wrapper.exists()
    assert (runtime.adapter_dir / "index.ts").exists()
    assert excluded == [layout_dir]
    verbs = [" ".join(call[0][4:7]) for call in fake.calls]  # node, openclaw.mjs, --profile klepa, then the command
    assert any("config validate" in verb for verb in verbs)
    assert any("database ownership claim" in verb for verb in verbs)
    # channel mode fetches the members' memory search assets, which no test downloads (conftest: no_asset_download)
    assert not [line for line in said if line.startswith("warning") and "memory assets" not in line]


def test_install_warns_when_the_model_api_is_not_allowed(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "rt"}"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + section))
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    said: list[str] = []
    host.install(cfg, say=said.append, run=FakeOpenClaw(runtime), exclude=lambda path: None)
    assert any("api.anthropic.com:443" in line for line in said)


def test_install_needs_core_to_run_the_gateway(make_config):
    with pytest.raises(rt.HostRuntimeError, match="launchd"):
        host.install(make_config())


def installed(cfg, **fake_args):
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime, **fake_args)
    host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    return runtime, fake


def test_login_hands_the_token_over_on_stdin_and_the_config_stays_cores(cfg):
    runtime, fake = installed(cfg, profiles=())
    before = (cfg.host_dir / "openclaw.json").read_bytes()
    assert host.login(cfg, TOKEN + "\n", run=fake) == "later"  # no gateway runs: it reads the token at its start
    argv, env, given = next(call for call in fake.calls if "paste-token" in call[0])
    assert TOKEN not in " ".join(argv)
    assert given == TOKEN + "\n"
    assert env == rt.gateway_env(runtime, reference.layout_of(cfg))  # the engine's own: the config stays read-only
    assert argv[-2:] == ["--profile-id", "anthropic:klepa"]
    assert (cfg.host_dir / "openclaw.json").read_bytes() == before


def test_login_stores_the_token_for_main_once_member_agents_exist(cfg):
    """#539: Core writes a member's own agent (#494); OpenClaw then stores a token only for a named agent. Members
    read main's."""
    _, fake = installed(cfg, profiles=(), agents=3)
    assert host.login(cfg, TOKEN, run=fake) == "later"
    argv = next(call[0] for call in fake.calls if "paste-token" in call[0])
    assert argv[argv.index("--agent") + 1] == "main"


def test_device_login_signs_in_for_main_once_member_agents_exist(openai_cfg):
    _, fake = installed(openai_cfg, profiles=(), agents=3)
    assert host.login_device(openai_cfg, run=fake, attached=fake, say=lambda line: None) == "later"
    argv = next(call[0] for call in fake.calls if "login" in call[0])
    assert argv[argv.index("--agent") + 1] == "main"


def test_a_running_gateway_is_asked_to_take_the_new_token(cfg):
    _, fake = installed(cfg, gateway_runs=True)
    assert host.login(cfg, TOKEN, run=fake) == "now"
    argv = next(call[0] for call in fake.calls if "models.authStatus" in call[0])
    assert json.loads(argv[argv.index("--params") + 1]) == {"refresh": True, "agentId": "main"}


def test_a_token_the_terminal_wrapped_is_joined(cfg):
    _, fake = installed(cfg)
    host.login(cfg, TOKEN[:40] + "\n" + TOKEN[40:] + "\n", run=fake)
    assert next(call[2] for call in fake.calls if "paste-token" in call[0]) == TOKEN + "\n"


def test_a_token_copied_with_its_frame_is_taken_out_of_it(cfg):
    _, fake = installed(cfg)
    framed = "\u2502 " + TOKEN[:40] + " \u2502\n\u2502 " + TOKEN[40:] + " \u2502\n"
    host.login(cfg, framed, run=fake)
    assert next(call[2] for call in fake.calls if "paste-token" in call[0]) == TOKEN + "\n"


@pytest.mark.parametrize("extra", ['"', "\u2026", "?", "Your token: "])
def test_a_paste_with_more_than_the_token_is_refused(cfg, extra):
    _, fake = installed(cfg)
    calls = len(fake.calls)
    with pytest.raises(rt.HostRuntimeError, match="only the token"):
        host.login(cfg, extra + TOKEN, run=fake)
    assert len(fake.calls) == calls


@pytest.mark.parametrize("token", ["", "hello", "sk-ant-oat01-too-short", "sk-ant-api03-" + "x" * 90])
def test_login_takes_only_a_setup_token(cfg, token):
    runtime = rt.Runtime(cfg.host.runtime_dir)
    fake = FakeOpenClaw(runtime)
    with pytest.raises(rt.HostRuntimeError, match="not a setup-token"):
        host.login(cfg, token, run=fake)
    assert fake.calls == []


def test_any_other_refusal_of_openclaw_is_reported(cfg):
    _, fake = installed(cfg, paste="Expected token starting with sk-ant-oat01-")
    with pytest.raises(rt.HostRuntimeError, match="did not store"):
        host.login(cfg, TOKEN, run=fake)


def test_status_shows_the_runtime_the_agent_the_model_and_cores_view(cfg):
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime)
    host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO event_log(at, kind, data) VALUES ('2026-10-04T10:00:00Z', 'host_state', ?)",
        (json.dumps({"state": "RUNNING", "reason": None}),),
    )
    conn.close()
    lines = host.status(cfg, run=fake, launchctl=fake)
    assert lines == [
        "runtime: Node v24.24.0, OpenClaw 2026.12.16",
        "gateway: not loaded (Core loads it when it runs)",
        "model token (anthropic:klepa): stored",
        "Core: not running; its last state was RUNNING since 2026-10-04T10:00:00Z",
    ]


def test_the_cli_reads_the_token_without_echo(cfg, monkeypatch, capsys, tmp_path):
    given = {}
    monkeypatch.setattr(cli, "_read_token", lambda: TOKEN)
    monkeypatch.setattr(cli.host, "login", lambda config, token: given.update(token=token) or "now")
    path = tmp_path / "config.toml"  # make_config wrote the config here
    assert cli.main(["host", "login", "--config", str(path)]) == 0
    assert given == {"token": TOKEN}
    out = capsys.readouterr().out
    assert TOKEN not in out
    assert "uses it now" in out
    assert f"{len(TOKEN)} characters" in out  # what the owner can check against the token they copied


def test_a_token_from_a_pipe_is_read_whole(cfg, monkeypatch, capsys, tmp_path):
    """pbpaste | klepa-core host login …: the token never appears on a screen or in a prompt."""
    import io

    given = {}
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(TOKEN[:40] + "\n" + TOKEN[40:] + "\n"))
    monkeypatch.setattr(cli.host, "login", lambda config, token: given.update(token=token) or "later")
    assert cli.main(["host", "login", "--config", str(tmp_path / "config.toml")]) == 0
    assert "".join(given["token"].split()) == TOKEN


def test_a_paste_on_a_terminal_is_read_whole_and_not_shown(monkeypatch):
    """A terminal or the display that printed the token can break it into lines; getpass took the first line only,
    stored a token cut short, and the rest of the paste ran as a command in the shell."""
    import pty
    import threading
    import time

    master, slave = pty.openpty()
    monkeypatch.setattr(cli.sys, "stdin", os.fdopen(slave, "r"))
    paste = (TOKEN[:50] + "\n" + TOKEN[50:] + "\n").encode()
    threading.Thread(target=lambda: (time.sleep(0.3), os.write(master, paste)), daemon=True).start()
    assert "".join(cli._read_token().split()) == TOKEN
    os.set_blocking(master, False)
    try:
        shown = os.read(master, 4096)
    except BlockingIOError:
        shown = b""
    assert TOKEN[:20].encode() not in shown
    assert TOKEN[50:70].encode() not in shown
    os.close(master)


def test_a_line_typed_later_is_not_part_of_the_paste():
    read, write = os.pipe()
    os.write(write, b"sk-ant-oat01-first\n")
    assert cli.read_paste(read, settle=0.05) == "sk-ant-oat01-first\n"
    os.write(write, b"later\n")
    os.close(write)
    assert os.read(read, 100) == b"later\n"
    os.close(read)


def test_a_host_problem_ends_the_command_with_its_own_code(cfg, monkeypatch, capsys, tmp_path):
    def broken(config):
        raise rt.HostRuntimeError("the gateway is not installed: run klepa-core host install first")

    monkeypatch.setattr(cli.host, "status", broken)
    assert cli.main(["host", "status", "--config", str(tmp_path / "config.toml")]) == 6
    assert "host install" in capsys.readouterr().err


def test_cores_view_says_whether_core_runs(cfg):
    """The event log keeps the supervisor's last state after Core stopped: only Core's lock tells whether it runs."""
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    assert host._core_view(cfg) == "not running; has not supervised a gateway yet"
    conn.execute(
        "INSERT INTO event_log(at, kind, data) VALUES ('2026-10-04T10:00:00Z', 'host_state', ?)",
        (json.dumps({"state": "STOPPED", "reason": "no_heartbeat"}),),
    )
    conn.close()
    assert host._core_view(cfg) == "not running; its last state was STOPPED (no_heartbeat) since 2026-10-04T10:00:00Z"
    lock = acquire_lock(cfg.data_dir / "core.lock")
    try:
        assert host._core_view(cfg) == "STOPPED (no_heartbeat) since 2026-10-04T10:00:00Z"
    finally:
        os.close(lock)


def test_core_view_without_a_database(cfg):
    assert host._core_view(cfg) == "no database yet"
    with closing(sqlite3.connect(cfg.core_db_path)):
        pass
    assert host._core_view(cfg).startswith("unreadable")


def test_uninstall_unloads_the_gateway_but_not_while_core_runs(cfg):
    _, fake = installed(cfg)
    (cfg.host_dir / "klepa.gateway.plist").write_text("x")
    (cfg.host_dir / "applied.sha256").write_text("x")
    lock = acquire_lock(cfg.data_dir / "core.lock")  # Core runs
    try:
        with pytest.raises(rt.HostRuntimeError, match="Core is running"):
            host.uninstall(cfg, launchctl=fake)
    finally:
        os.close(lock)
    assert not [call for call in fake.calls if call[0][:2] == ["launchctl", "bootout"]]
    host.uninstall(cfg, launchctl=fake)
    assert fake.calls[-1][0] == ["launchctl", "bootout", f"gui/{os.getuid()}/klepa.gateway"]
    assert not (cfg.host_dir / "klepa.gateway.plist").exists()
    assert not (cfg.host_dir / "applied.sha256").exists()


def test_allowed_lists_the_ids_a_gateway_admits_and_whose_each_is(cfg, capsys, tmp_path):
    """Review 1's M11: a gateway somebody else runs admits people by stand-ins, which only Core can work out."""
    assert cli.main(["host", "allowed", "--config", str(tmp_path / "config.toml")]) == 0
    out = capsys.readouterr().out
    key = cfg.adapter_key_path.read_bytes()
    listed = [line.split(maxsplit=1) for line in out.splitlines() if line.startswith("  ")]
    expected = [*(stand_in(key, member.person_id) for member in cfg.members), probe_peer(key)]
    assert [int(peer) for peer, _ in listed] == expected
    assert [whose for _, whose in listed] == [*(member.person_id for member in cfg.members), "the live probe"]
    assert not [member for member in cfg.members if str(member.telegram_id) in out]  # never a Telegram id


def test_a_running_gateway_is_stopped_for_the_token_and_core_told_why(cfg):
    """OpenClaw 2026.10 stores a token only while no gateway owns its state: login stops Core's gateway, stores the
    token, and leaves a mark, so that Core starts the gateway again without an alert."""
    _, fake = installed(cfg)
    fake.owned, fake.busy = True, 2  # and Core's own start may hold the state for a moment
    assert host.login(cfg, TOKEN, run=fake) == "restarted"
    verbs = [call[0][1] for call in fake.calls if call[0][0] == "launchctl"]
    assert verbs == ["bootout"]
    assert (cfg.host_dir / "login.pending").read_text().startswith("stopped")
    assert "anthropic:klepa" in fake.profiles


def test_a_state_another_openclaw_owns_is_named_and_nothing_is_stopped(cfg):
    _, fake = installed(cfg)
    fake.owned, fake.loaded = True, False  # not Core's gateway: an openclaw run by hand, say
    with pytest.raises(rt.HostRuntimeError, match="another OpenClaw"):
        host.login(cfg, TOKEN, run=fake)
    assert not (cfg.host_dir / "login.pending").exists()


def test_a_token_that_fails_after_the_stop_still_lets_core_start_the_gateway(cfg):
    """The gateway is down already: Core starts it again with the token it had, quietly."""
    _, fake = installed(cfg)
    fake.owned = True
    fake.paste = "Error: token rejected"
    with pytest.raises(rt.HostRuntimeError, match="did not store"):
        host.login(cfg, TOKEN, run=fake)
    assert (cfg.host_dir / "login.pending").read_text().startswith("stopped")


def test_installing_again_while_the_gateway_runs_keeps_cores_claim(cfg):
    """OpenClaw 2026.10 refuses an ownership claim while a gateway runs: a state Core already manages needs none."""
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime)
    host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    fake.owned = True  # Core runs its gateway now
    host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    claims = [call for call in fake.calls if "claim" in call[0]]
    assert len(claims) == 1


def doctor_calls(fake):
    return [call for call in fake.calls if "doctor" in call[0]]


def older_state(cfg, version="2026.9.4"):
    """A state an older OpenClaw left: its agent database, and the version Core last made it ready for."""
    folder = cfg.host_dir
    for part in ("state", "agents", "main", "agent"):
        folder = folder / part
        folder.mkdir(mode=0o700, exist_ok=True)
    if version is not None:
        (cfg.host_dir / "state.version").write_text(version + "\n")


def test_a_new_state_is_marked_ready_without_doctor(cfg):
    _, fake = installed(cfg)
    assert (cfg.host_dir / "state.version").read_text().strip() == rt.OPENCLAW_VERSION
    assert not doctor_calls(fake)


@pytest.mark.parametrize("version", ["2026.9.4", None])
def test_an_older_state_is_migrated_by_doctor_with_the_gateway_stopped(cfg, version):
    cfg.host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    older_state(cfg, version)
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime)
    fake.claimed = "klepa-core"  # the older install claimed the state
    fake.owned = True  # and its gateway still runs
    said: list[str] = []
    host.install(cfg, say=said.append, run=fake, exclude=lambda path: None)
    [doctor] = doctor_calls(fake)
    assert doctor[0][-3:] == ["doctor", "--fix", "--non-interactive"]
    assert doctor[1]["OPENCLAW_STATE_DIR"] == str(cfg.host_dir / "state")
    order = [
        " ".join(call[0][:2]) if call[0][0] == "launchctl" else "doctor"
        for call in fake.calls
        if call[0][0] == "launchctl" or "doctor" in call[0]
    ]
    assert order == ["launchctl bootout", "doctor"]
    log = cfg.host_dir / "logs" / f"doctor-{rt.OPENCLAW_VERSION}.log"
    assert "v19 -> v27" in log.read_text()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert (cfg.host_dir / "state.version").read_text().strip() == rt.OPENCLAW_VERSION
    assert any(rt.OPENCLAW_VERSION in line for line in said)


def test_a_migration_needs_core_stopped(cfg):
    cfg.host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    older_state(cfg)
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime)
    lock = acquire_lock(cfg.data_dir / "core.lock")
    try:
        with pytest.raises(rt.HostRuntimeError, match="service uninstall"):
            host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    finally:
        os.close(lock)
    assert not doctor_calls(fake)
    assert not [call for call in fake.calls if call[0][0] == "launchctl"]
    assert (cfg.host_dir / "state.version").read_text().strip() == "2026.9.4"


def test_a_failed_migration_leaves_the_state_unmarked_and_names_its_log(cfg):
    cfg.host_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    older_state(cfg)
    runtime = rt.Runtime(cfg.host.runtime_dir)
    installed_node(runtime)
    fake = FakeOpenClaw(runtime)
    fake.doctor = (1, "Doctor could not repair the agent database\n")
    with pytest.raises(rt.HostRuntimeError, match=f"doctor-{rt.OPENCLAW_VERSION}.log"):
        host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    assert (cfg.host_dir / "state.version").read_text().strip() == "2026.9.4"
    assert "could not repair" in (cfg.host_dir / "logs" / f"doctor-{rt.OPENCLAW_VERSION}.log").read_text()


def test_installing_again_on_a_ready_state_runs_no_doctor_and_stops_nothing(cfg):
    _, fake = installed(cfg)
    older_state(cfg, rt.OPENCLAW_VERSION)
    fake.owned = True  # Core runs its gateway now
    host.install(cfg, say=lambda line: None, run=fake, exclude=lambda path: None)
    assert not doctor_calls(fake)
    assert not [call for call in fake.calls if call[0][0] == "launchctl"]


def test_layout_of_a_named_instance_carries_its_gateway_label(cfg):
    import dataclasses

    from klepa_core.host import reference

    assert reference.layout_of(cfg).label == "klepa.gateway"
    assert reference.layout_of(dataclasses.replace(cfg, instance="family")).label == "klepa.family.gateway"


@pytest.fixture
def openai_cfg(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        'model = "openai/gpt-5.6-terra"\negress_allow = ["chatgpt.com:443", "auth.openai.com:443"]\n'
    )
    return make_config(text=channel_host(BASE_CONFIG + section))


def test_device_login_runs_openclaw_with_the_profile(openai_cfg):
    _, fake = installed(openai_cfg, profiles=())
    assert host.login_device(openai_cfg, run=fake, attached=fake, say=lambda line: None) == "later"
    argv, env, given = next(call for call in fake.calls if "login" in call[0])
    assert argv[-9:] == [
        "auth", "login", "--agent", "main", "--provider", "openai", "--device-code", "--profile-id", "openai:klepa"
    ]  # fmt: skip
    assert env == rt.gateway_env(rt.Runtime(openai_cfg.host.runtime_dir), reference.layout_of(openai_cfg))
    assert given is None  # nothing is typed in for the person: they see OpenClaw's link and code themselves


def test_device_login_stops_cores_gateway_when_it_owns_the_state(openai_cfg):
    _, fake = installed(openai_cfg, profiles=())
    fake.owned = True
    assert host.login_device(openai_cfg, run=fake, attached=fake, say=lambda line: None) == "restarted"
    bootouts = [call[0] for call in fake.calls if call[0][:2] == ["launchctl", "bootout"]]
    assert bootouts == [["launchctl", "bootout", f"gui/{os.getuid()}/klepa.gateway"]]


def test_device_login_failure_is_reported(openai_cfg):
    _, fake = installed(openai_cfg, profiles=(), paste="refused")
    with pytest.raises(rt.HostRuntimeError, match="did not sign in"):
        host.login_device(openai_cfg, run=fake, attached=fake, say=lambda line: None)


def test_paste_login_refuses_a_chatgpt_config(openai_cfg):
    with pytest.raises(rt.HostRuntimeError, match="device code"):
        host.login(openai_cfg, TOKEN)


def test_device_login_refuses_a_claude_config(cfg):
    with pytest.raises(rt.HostRuntimeError, match="setup-token"):
        host.login_device(cfg, say=lambda line: None)


def test_the_cli_signs_in_by_device_code_for_chatgpt(openai_cfg, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "_read_token", lambda: pytest.fail("no token is pasted for ChatGPT"))
    monkeypatch.setattr(cli.host, "login_device", lambda config, say: "now")
    assert cli.main(["host", "login", "--config", str(tmp_path / "config.toml")]) == 0
    assert "openai:klepa" in capsys.readouterr().out


def test_status_names_the_chatgpt_profile(openai_cfg):
    _, fake = installed(openai_cfg, profiles=("openai:klepa",))
    lines = host.status(openai_cfg, run=fake, launchctl=fake)
    assert "model token (openai:klepa): stored" in lines


def test_device_login_that_expires_says_so(openai_cfg):
    _, fake = installed(openai_cfg, profiles=())

    def expired(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    with pytest.raises(rt.HostRuntimeError, match="expired"):
        host.login_device(openai_cfg, run=fake, attached=expired, say=lambda line: None)


def test_install_for_chatgpt_does_not_ask_for_anthropic(openai_cfg):
    runtime = rt.Runtime(openai_cfg.host.runtime_dir)
    installed_node(runtime)
    said: list[str] = []
    host.install(openai_cfg, say=said.append, run=FakeOpenClaw(runtime), exclude=lambda path: None)
    assert not [line for line in said if "anthropic" in line]


def test_the_cli_install_hint_fits_chatgpt(openai_cfg, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli.host, "install", lambda config: rt.Runtime(tmp_path / "rt"))
    assert cli.main(["host", "install", "--config", str(tmp_path / "config.toml")]) == 0
    out = capsys.readouterr().out
    assert "setup-token" not in out
    assert "device code" in out


def _free_port() -> int:
    import socket

    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _accepts(port: int) -> bool:
    import socket

    with closing(socket.socket()) as client:
        client.settimeout(2.0)
        return client.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture
def proxied_cfg(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "runtime"}"\n'
        f'model = "openai/gpt-5.6-terra"\nproxy_port = {_free_port()}\n'
        'egress_allow = ["chatgpt.com:443", "auth.openai.com:443"]\n'
    )
    return make_config(text=channel_host(BASE_CONFIG + section))


def test_login_egress_serves_the_port_while_core_is_stopped(proxied_cfg):
    port = proxied_cfg.host.proxy_port
    assert not _accepts(port)
    with host.login_egress(proxied_cfg):
        assert _accepts(port)
    assert not _accepts(port)


def test_login_egress_keeps_the_allow_list(proxied_cfg):
    import socket

    with (
        host.login_egress(proxied_cfg),
        closing(socket.create_connection(("127.0.0.1", proxied_cfg.host.proxy_port))) as client,
    ):
        client.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        assert client.recv(64).startswith(b"HTTP/1.1 403")


def test_login_egress_leaves_cores_own_proxy_alone(proxied_cfg):
    import socket

    with closing(socket.socket()) as core:
        core.bind(("127.0.0.1", proxied_cfg.host.proxy_port))
        core.listen()
        with host.login_egress(proxied_cfg):
            pass  # Core's proxy serves the login: nothing else binds the port


def test_device_login_signs_in_through_the_egress(openai_cfg):
    _, fake = installed(openai_cfg, profiles=())
    serving: list[bool] = []

    class Egress:
        def __init__(self, cfg):
            assert cfg is openai_cfg

        def __enter__(self):
            serving.append(True)

        def __exit__(self, *exc):
            serving.append(False)

    seen = []

    def attached(argv, **kwargs):
        seen.append(list(serving))
        return fake(argv, **kwargs)

    host.login_device(openai_cfg, run=fake, attached=attached, say=lambda line: None, egress=Egress)
    assert seen == [[True]]
    assert serving == [True, False]


def test_the_models_the_account_offers_are_read_from_openclaw(openai_cfg):
    listing = {
        "models": [
            {"key": "openai/gpt-5.6-sol", "name": "GPT-5.6 Sol", "available": True},
            {"key": "openai/gpt-6.1-sol", "name": "GPT-6.1-Sol", "available": True},
            {"key": "openai/gpt-old", "name": "Old", "available": False},
            {"key": "openai/bad id; rm", "name": "Bad", "available": True},
            {"name": "No key", "available": True},
        ]
    }
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(listing), "")

    assert host.available_models(openai_cfg, run=run) == [
        ("openai/gpt-5.6-sol", "GPT-5.6 Sol"),
        ("openai/gpt-6.1-sol", "GPT-6.1-Sol"),
    ]
    # --refresh: with the gateway stopped, OpenClaw otherwise shows its local cache, empty for an account's models
    # (live trial, 2026-12-08)
    assert seen[0][-6:] == ["models", "list", "--provider", "openai", "--json", "--refresh"]


@pytest.mark.parametrize(
    ("outcomes", "listed"),
    [
        ([{"provider": "openai", "profileId": "p", "status": "ready"}], True),
        ([{"provider": "OpenAI", "profileId": "p", "status": "ready"}], True),
        ([{"provider": "openai", "profileId": "p", "status": "refreshFailed"}], False),
        ([{"provider": "openai", "profileId": "p", "status": "auth-rejected"}], False),
        ([{"provider": "anthropic", "profileId": "p", "status": "ready"}], True),  # none for openai: cannot tell
        (None, True),  # re-review of #445: a provider OpenClaw gives no outcome for (a setup-token profile)
    ],
)
def test_a_list_the_account_gave_now_needs_its_provider_ready(openai_cfg, outcomes, listed):
    """Review of #445, I2: when its refresh fails short of a refused sign-in, OpenClaw prints the list it stored,
    `available: true`, and exits 0; only its provider outcome tells whether the account answered. A provider with no
    outcome at all is not refused: a move could never pass its preflight."""
    listing = {"models": [{"key": "openai/gpt-5.6-sol", "name": "Sol", "available": True}]}
    if outcomes is not None:
        listing["providerOutcomes"] = outcomes

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, json.dumps(listing), "")

    assert host.available_models(openai_cfg, run=run) == [("openai/gpt-5.6-sol", "Sol")]
    assert host.available_models(openai_cfg, run=run, reached=True) == (
        [("openai/gpt-5.6-sol", "Sol")] if listed else []
    )


def test_no_model_list_is_no_list(openai_cfg):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "busy")

    assert host.available_models(openai_cfg, run=run) == []


def test_models_lists_what_the_account_offers(cfg, capsys, tmp_path, monkeypatch):
    """A hand install picks its model the way setup does: from the account's list, which Klepa never keeps."""
    offered = [("anthropic/claude-x-1", "Claude X 1"), ("anthropic/claude-x-2", "Claude X 2")]
    monkeypatch.setattr(host, "available_models", lambda cfg: offered)
    assert cli.main(["host", "models", "--config", str(tmp_path / "config.toml")]) == 0
    out = capsys.readouterr().out
    assert "  anthropic/claude-x-1  Claude X 1" in out
    assert "host.model" in out


def test_models_says_when_the_list_cannot_be_read(cfg, capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(host, "available_models", lambda cfg: [])
    assert cli.main(["host", "models", "--config", str(tmp_path / "config.toml")]) == 1
    assert "host login" in capsys.readouterr().err


def test_whether_the_account_still_offers_the_configured_model(cfg, monkeypatch):
    """True or False from the account's list; None when the list cannot be read, which tells nothing."""
    listings = {
        "offered": [("anthropic/claude-test", "Claude Test"), ("anthropic/claude-x-2", "Claude X 2")],
        "gone": [("anthropic/claude-x-2", "Claude X 2")],
        "unknown": [],
    }
    for case, expected in (("offered", True), ("gone", False), ("unknown", None)):
        monkeypatch.setattr(host, "available_models", lambda cfg, case=case: listings[case])
        assert host.model_offered(cfg) is expected


def _status(auth_status="usable", reason="owner-plugin-not-activatable", oauth="ok", provider="openai"):
    """`models status --json` as OpenClaw 2026.12.16 prints it for a ChatGPT sign-in with the gateway down (#482)."""
    return {
        "auth": {
            "runtimeAuthRoutes": [
                {
                    "provider": provider,
                    "runtime": "codex",
                    "status": "unavailable",
                    "authStatus": auth_status,
                    "runtimeStatus": "unavailable",
                    "runtimeReason": reason,
                }
            ],
            "oauth": {"providers": [{"provider": provider, "status": oauth}]},
        }
    }


@pytest.mark.parametrize(
    ("status", "listed"),
    [
        (_status(), True),  # the sign-in is usable; only a gateway activates the harness that would ask the account
        (_status(oauth="expiring"), True),
        (_status(oauth="expired"), False),  # OpenClaw counts a failed refresh as expired (#436)
        (_status(oauth="missing"), False),
        (_status(auth_status="missing"), False),
        (_status(reason="owner-plugin-unverified"), False),
        (_status(provider="anthropic"), False),
        ({}, False),
    ],
)
def test_a_signin_only_a_running_gateway_could_ask_is_not_refused(openai_cfg, status, listed):
    """#482: with the new install's gateway down, as in every move, OpenClaw's CLI has no plugin for the codex harness
    that asks a ChatGPT account, so its refresh says unavailable. The account cannot be asked then; a stored sign-in
    with no failed refresh recorded is not refused, and the caller is told it went unasked."""
    listing = {
        "models": [{"key": "openai/gpt-5.6-sol", "name": "Sol", "available": True}],
        "providerOutcomes": [{"provider": "openai", "profileId": "openai:klepa", "status": "unavailable"}],
    }

    def run(argv, **kwargs):
        answer = status if "status" in argv else listing
        return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")

    unasked: list[str] = []
    expected = [("openai/gpt-5.6-sol", "Sol")] if listed else []
    assert host.available_models(openai_cfg, run=run, reached=True, unasked=unasked.append) == expected
    assert len(unasked) == (1 if listed else 0)


@pytest.mark.parametrize("outcome", ["auth-rejected", "refreshFailed"])
def test_a_refusal_is_a_refusal_even_with_a_stored_signin(openai_cfg, outcome):
    """Review of #498: `models status` asks no account, so a revoked token still shows `ok` there; only an
    `unavailable` refresh, the account not asked at all, may fall back to it."""
    listing = {
        "models": [{"key": "openai/gpt-5.6-sol", "name": "Sol", "available": True}],
        "providerOutcomes": [{"provider": "openai", "profileId": "openai:klepa", "status": outcome}],
    }

    def run(argv, **kwargs):
        answer = _status() if "status" in argv else listing
        return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")

    assert host.available_models(openai_cfg, run=run, reached=True) == []


@pytest.fixture
def channel_cfg(make_config, short_dir, tmp_path):
    section = (
        f'\n[host]\nmodel = "anthropic/claude-test"\negress_allow = ["api.anthropic.com:443"]\nmode = "channel"\n'
        f'socket = "{short_dir / "run" / "adapter.sock"}"\nruntime_dir = "{tmp_path / "rt"}"\n'
    )
    return make_config(text=BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1) + section)


def test_a_channel_install_fetches_the_local_search_and_the_table_uses_it(channel_cfg, monkeypatch):
    """#494 part C (spec 5.4): llama-server and the embedding model, fetched and checked like Node."""
    from klepa_core.host import memoryassets

    runtime = rt.Runtime(channel_cfg.host.runtime_dir)
    installed_node(runtime)
    fetched: list[str] = []

    def ensure(root, *, fetch, say):
        fetched.append(str(root))
        assert fetch is sentinel
        return memoryassets.MemoryAssets(server=root / "llama-server", model=root / "e.gguf")

    sentinel = object()
    monkeypatch.setattr(memoryassets, "ensure", ensure)
    monkeypatch.setattr(memoryassets, "ready", lambda root: memoryassets.MemoryAssets(root / "s", root / "e.gguf"))
    host.install(
        channel_cfg, say=lambda line: None, run=FakeOpenClaw(runtime), exclude=lambda path: None, fetch=sentinel
    )
    assert fetched == [str(runtime.root)]
    config = json.loads((channel_cfg.host_dir / "openclaw.json").read_text())
    assert config["memory"]["search"]["provider"] == "local"


def test_a_failed_fetch_of_the_local_search_warns_and_the_install_goes_on(channel_cfg, monkeypatch):
    from klepa_core.host import memoryassets

    runtime = rt.Runtime(channel_cfg.host.runtime_dir)
    installed_node(runtime)

    def ensure(root, *, fetch, say):
        raise memoryassets.AssetError("e.gguf does not match its pinned SHA-256; nothing was installed")

    monkeypatch.setattr(memoryassets, "ensure", ensure)
    said: list[str] = []
    host.install(channel_cfg, say=said.append, run=FakeOpenClaw(runtime), exclude=lambda path: None)
    assert any(line.startswith("warning: e.gguf does not match") and "keyword" in line for line in said)
    config = json.loads((channel_cfg.host_dir / "openclaw.json").read_text())
    assert config["memory"]["search"]["provider"] == "none"
