"""The watchdog (spec 9, acceptance 12, 19, 27): a stdlib-only script under its own launchd agent."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from klepa_core import watchdog
from klepa_core.watchdog import Agent, decide, parse_agent

T0 = 1_800_000_000.0
DOWN = Agent(False, None, None)
HUNG = Agent(True, 42, 1)
TEXTS = {key: f"text of {key}" for key in watchdog.ALERT_KEYS}


def brief(beat_at: float, chat_id: int | None = 7, **extra: object) -> dict:
    return {
        "version": 1,
        "beat_at": beat_at,
        "chat_id": chat_id,
        "token_file": None,
        "api_root": "https://api.example",
        "texts": TEXTS,
        **extra,
    }


class Rounds:
    """Runs `decide` round after round, committing every send unless told otherwise."""

    def __init__(self) -> None:
        self.state: dict = {}

    def at(self, now: float, beat_at: float, agent: Agent = DOWN, *, sent: bool = True) -> watchdog.Decision:
        decision = decide(brief(beat_at), self.state, agent, now)
        self.state = decision.commit(set(decision.sends) if sent else set())
        return decision


def test_a_fresh_heartbeat_sends_nothing():
    rounds = Rounds()
    for i in range(5):
        decision = rounds.at(T0 + 300 * i, T0 + 300 * i - 20, HUNG)
        assert decision.sends == []
        assert decision.restart is False


def test_no_heartbeat_for_ten_minutes_with_the_agent_down_alerts_down():
    rounds = Rounds()
    assert rounds.at(T0 - 300, T0).sends == []
    assert rounds.at(T0, T0).sends == []
    assert rounds.at(T0 + 300, T0).sends == []
    decision = rounds.at(T0 + 600, T0)
    assert decision.sends == ["watchdog_down"]
    assert decision.restart is False


def test_down_repeats_every_six_hours():
    rounds = Rounds()
    rounds.at(T0, T0)
    assert rounds.at(T0 + 300, T0).sends == []
    assert rounds.at(T0 + 600, T0).sends == ["watchdog_down"]
    now = T0 + 600
    while now + 300 < T0 + 600 + 21600:
        now += 300
        assert rounds.at(now, T0).sends == [], now
    assert rounds.at(T0 + 600 + 21600, T0).sends == ["watchdog_down"]


def test_a_hung_core_is_restarted_once_then_only_reported():
    rounds = Rounds()
    rounds.at(T0, T0, HUNG)
    rounds.at(T0 + 300, T0, HUNG)
    decision = rounds.at(T0 + 600, T0, HUNG)
    assert decision.restart is True
    assert decision.sends == ["watchdog_hung_restarted"]
    decision = rounds.at(T0 + 900, T0, HUNG)
    assert decision.restart is False
    assert decision.sends == []
    decision = rounds.at(T0 + 1200, T0, HUNG)
    assert decision.restart is False
    assert decision.sends == ["watchdog_down"]
    for i in range(1, 100):
        assert rounds.at(T0 + 1200 + 300 * i, T0, HUNG).restart is False


def test_core_back_after_an_alert_says_so_once():
    rounds = Rounds()
    rounds.at(T0, T0, HUNG)
    rounds.at(T0 + 300, T0, HUNG)
    assert rounds.at(T0 + 600, T0, HUNG).restart is True
    assert rounds.at(T0 + 900, T0 + 880, HUNG).sends == ["watchdog_back"]
    assert rounds.at(T0 + 1200, T0 + 1180, HUNG).sends == []
    # a new outage later may restart again
    rounds.at(T0 + 1500, T0 + 1180, HUNG)
    decision = rounds.at(T0 + 1800, T0 + 1180, HUNG)
    assert decision.restart is True
    assert decision.sends == ["watchdog_hung_restarted"]


def test_no_back_message_without_an_alert():
    rounds = Rounds()
    rounds.at(T0, T0, HUNG)
    rounds.at(T0 + 300, T0, HUNG)
    assert rounds.at(T0 + 600, T0 + 590, HUNG).sends == []


def test_a_crash_loop_alerts_looping_once_an_hour():
    rounds = Rounds()
    beat = T0  # Core never lives long enough to beat often; only `runs` matters here
    assert rounds.at(T0, beat, Agent(True, None, 5)).sends == []
    assert rounds.at(T0 + 300, beat + 300, Agent(True, None, 6)).sends == []
    assert rounds.at(T0 + 600, beat + 600, Agent(True, None, 8)).sends == ["watchdog_looping"]
    runs, now = 8, T0 + 600
    while now + 300 < T0 + 600 + 3600:
        now, runs = now + 300, runs + 2
        assert "watchdog_looping" not in rounds.at(now, now, Agent(True, None, runs)).sends
    assert rounds.at(T0 + 600 + 3600, T0 + 4200, Agent(True, None, runs + 2)).sends == ["watchdog_looping"]


def test_runs_reset_or_missing_is_not_a_loop():
    rounds = Rounds()
    for i, runs in enumerate((9, 1, 2, 3)):
        assert rounds.at(T0 + 300 * i, T0 + 300 * i, Agent(True, 1, runs)).sends == []
    rounds = Rounds()
    for i in range(10):
        assert rounds.at(T0 + 300 * i, T0 + 300 * i, Agent(True, 1, None)).sends == []


def test_wake_from_sleep_is_not_an_outage():
    rounds = Rounds()
    rounds.at(T0, T0)
    assert rounds.at(T0 + 7200, T0).sends == []
    assert rounds.at(T0 + 7500, T0).sends == []
    assert rounds.at(T0 + 7800, T0).sends == ["watchdog_down"]


def test_a_failed_send_is_tried_again_next_run():
    rounds = Rounds()
    rounds.at(T0, T0)
    rounds.at(T0 + 300, T0)
    assert rounds.at(T0 + 600, T0, sent=False).sends == ["watchdog_down"]
    assert rounds.at(T0 + 900, T0).sends == ["watchdog_down"]
    assert rounds.at(T0 + 1200, T0).sends == []


PRINT = """gui/501/klepa.core = {
\tactive count = 1
\tpath = /Users/x/Library/LaunchAgents/klepa.core.plist
\tstate = running

\tprogram = /x/python
\truns = 5
\tpid = 17168
\tlast exit code = 0
\tendpoints = {
\t\tstate = active
\t}
\tspawn type = daemon
\t\tpid = 99
\t\truns = 77
}
"""


def test_parse_agent_reads_the_service_not_its_nested_sections():
    assert parse_agent(0, PRINT) == Agent(True, 17168, 5)
    assert parse_agent(113, "Could not find service") == Agent(False, None, None)
    assert parse_agent(0, "state = waiting\n") == Agent(True, None, None)


class FakeRun:
    def __init__(self, returncode: int = 0, stdout: str = PRINT) -> None:
        self.calls: list[list[str]] = []
        self.returncode, self.stdout = returncode, stdout

    def __call__(self, argv):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


class FakeSend:
    def __init__(self, ok: bool = True) -> None:
        self.calls: list[tuple[str, int, str]] = []
        self.ok = ok

    def __call__(self, url: str, chat_id: int, text: str, thread: int | None = None) -> bool:
        self.calls.append((url, chat_id, text) if thread is None else (url, chat_id, text, thread))
        return self.ok


def _files(tmp_path: Path, beat_at: float, **extra: object) -> tuple[Path, Path]:
    token = tmp_path / "service.token"
    token.write_text("123:SECRET-TOKEN\n")
    token.chmod(0o600)
    brief_path = tmp_path / watchdog.BRIEF_NAME
    brief_path.write_text(json.dumps(brief(beat_at, token_file=str(token), **extra) | extra))
    return brief_path, tmp_path / watchdog.STATE_NAME


def _main(brief_path: Path, state_path: Path, now: float, run: FakeRun, send: FakeSend, slept=None) -> int:
    argv = ["--brief", str(brief_path), "--state", str(state_path)]
    sleep = (lambda seconds: None) if slept is None else slept.append
    return watchdog.main(argv, run=run, send=send, clock=lambda: now, sleep=sleep)


def test_main_sends_through_the_service_bot_and_restarts_core(tmp_path, capsys):
    brief_path, state_path = _files(tmp_path, T0)
    run, send = FakeRun(), FakeSend()
    for now in (T0, T0 + 300, T0 + 600):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert run.calls[-1] == ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/klepa.core"]
    assert run.calls[0] == ["launchctl", "print", f"gui/{os.getuid()}/klepa.core"]
    assert send.calls == [("https://api.example/bot123:SECRET-TOKEN/sendMessage", 7, "text of watchdog_hung_restarted")]
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert json.loads(state_path.read_text())["last_run"] == T0 + 600
    assert "SECRET" not in capsys.readouterr().err


def test_before_restarting_a_hung_core_it_asks_core_for_its_stack(tmp_path):
    """#491: Core's loop stopped for 11 minutes and the restart left no trace of what blocked it."""
    brief_path, state_path = _files(tmp_path, T0)
    run, send, slept = FakeRun(), FakeSend(), []
    for now in (T0, T0 + 300, T0 + 600):
        _main(brief_path, state_path, now, run, send, slept)
    target = f"gui/{os.getuid()}/klepa.core"
    assert run.calls[-2:] == [["launchctl", "kill", "SIGUSR1", target], ["launchctl", "kickstart", "-k", target]]
    assert slept == [watchdog.STACK_WAIT]


def test_a_stack_request_that_fails_is_logged_and_core_is_still_restarted(tmp_path, capsys):
    brief_path, state_path = _files(tmp_path, T0)

    class KillFails(FakeRun):
        def __call__(self, argv):
            done = super().__call__(argv)
            return subprocess.CompletedProcess(argv, 3, "", "") if argv[1] == "kill" else done

    run, send = KillFails(), FakeSend()
    for now in (T0, T0 + 300, T0 + 600):
        _main(brief_path, state_path, now, run, send)
    assert run.calls[-1][:3] == ["launchctl", "kickstart", "-k"]
    assert "stack not asked for (launchctl exit 3)" in capsys.readouterr().err


def test_no_brief_or_a_bad_brief_logs_and_exits_cleanly(tmp_path, capsys):
    state_path = tmp_path / watchdog.STATE_NAME
    run, send = FakeRun(returncode=113, stdout=""), FakeSend()
    assert _main(tmp_path / "missing.json", state_path, T0, run, send) == 0
    bad = tmp_path / "bad.json"
    for content in ("{", json.dumps(brief(T0) | {"version": 99}), json.dumps([1, 2])):
        bad.write_text(content)
        assert _main(bad, state_path, T0 + 3600, run, send) == 0
    # a missing token file: nothing is sent, nothing crashes
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(json.dumps(brief(T0) | {"token_file": str(tmp_path / "gone.token")}))
    for now in (T0 + 7200, T0 + 7500, T0 + 7800):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert send.calls == []
    assert "Traceback" not in capsys.readouterr().err


def test_without_a_bound_chat_it_only_logs(tmp_path, capsys):
    brief_path, state_path = _files(tmp_path, T0, chat_id=None)
    run, send = FakeRun(returncode=113, stdout=""), FakeSend()
    for now in (T0, T0 + 300, T0 + 600):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert send.calls == []
    assert json.loads(state_path.read_text())["last_run"] == T0 + 600
    assert "no service chat" in capsys.readouterr().err


SCRIPT = Path(watchdog.__file__)


def test_the_watchdog_imports_only_the_standard_library():
    tree = ast.parse(SCRIPT.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports"
            names.add(str(node.module).split(".")[0])
    assert names
    assert names <= set(sys.stdlib_module_names) | {"__future__"}, names


def test_the_watchdog_runs_isolated(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--brief",
            str(tmp_path / "none.json"),
            "--state",
            str(tmp_path / "s.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "s.json").exists()


def test_a_short_sleep_is_not_a_hang():
    """Final review I1: a lid closed for 10-15 minutes: launchd's missed round runs at wake, before Core beats again."""
    rounds = Rounds()
    rounds.at(T0, T0 - 10, HUNG)
    decision = rounds.at(T0 + 850, T0 + 240, HUNG)
    assert decision.sends == []
    assert decision.restart is False


def test_waking_during_an_outage_is_not_back():
    """Final review I2: Core is still down after a night's sleep: no "back", and no second restart."""
    rounds = Rounds()
    rounds.at(T0, T0, HUNG)
    rounds.at(T0 + 300, T0, HUNG)
    assert rounds.at(T0 + 600, T0, HUNG).restart is True
    rounds.at(T0 + 900, T0, HUNG)
    assert rounds.at(T0 + 1200, T0, HUNG).sends == ["watchdog_down"]
    for now in (T0 + 30000, T0 + 30300):
        decision = rounds.at(now, T0, HUNG)
        assert decision.sends == []
        assert decision.restart is False
    decision = rounds.at(T0 + 30600, T0, HUNG)
    assert decision.restart is False
    assert decision.sends == ["watchdog_down"]  # the six hours since the last "down" passed during the sleep


# ---- planned restarts (#161) ----------------------------------------------------------------------------------------
def test_planned_restarts_are_no_crash_loop():
    """An upgrade day: three `service restart`s within half an hour grow launchd's runs, and each run ended in order."""
    state: dict = {}
    planned: list[float] = []
    for i, runs in enumerate((5, 6, 7, 8)):
        now = T0 + 300 * i
        if i:
            planned.append(now - 10)  # the run before ended in order just before this one began
        decision = decide(brief(now), state, Agent(True, 1, runs), now, planned=planned)
        assert decision.sends == []
        state = decision.commit(set())


def test_unplanned_runs_still_make_a_loop_next_to_planned_ones():
    state: dict = {}
    sends = []
    for i, runs in enumerate((5, 6, 8, 9)):
        now = T0 + 300 * i
        decision = decide(brief(now), state, Agent(True, 1, runs), now, planned=[T0 + 290])
        sends += decision.sends
        state = decision.commit(set(decision.sends))
    assert "watchdog_looping" in sends


def test_an_orderly_end_is_noted_for_the_watchdog(tmp_path):
    watchdog.note_planned_restart(tmp_path, now=T0 - 4000)  # outside the window: dropped
    watchdog.note_planned_restart(tmp_path, now=T0)
    assert watchdog.planned_restarts(tmp_path, now=T0 + 10) == [T0]
    mode = stat.S_IMODE((tmp_path / watchdog.PLANNED_NAME).stat().st_mode)
    assert mode == 0o600


def test_core_notes_an_orderly_end(tmp_path, monkeypatch, make_config):
    """Core's serve path leaves the note after its loop ended in order; a crash leaves none."""
    from klepa_core import __main__

    cfg = make_config()

    async def ends_in_order(cfg):
        return 0

    monkeypatch.setattr(__main__, "_run_with_signals", ends_in_order)
    assert __main__._serve(cfg) == 0
    assert watchdog.planned_restarts(cfg.data_dir, now=__import__("time").time())

    async def crashes(cfg):
        raise RuntimeError("boom")

    (cfg.data_dir / watchdog.PLANNED_NAME).unlink()
    monkeypatch.setattr(__main__, "_run_with_signals", crashes)
    with pytest.raises(RuntimeError):
        __main__._serve(cfg)
    assert not (cfg.data_dir / watchdog.PLANNED_NAME).exists()


def test_round_kickstarts_the_given_label(tmp_path):
    brief_path, state_path = _files(tmp_path, T0)
    run, send = FakeRun(), FakeSend()
    for now in (T0, T0 + 300, T0 + 600):
        argv = ["--brief", str(brief_path), "--state", str(state_path), "--label", "klepa.family.core"]
        assert watchdog.main(argv, run=run, send=send, clock=lambda now=now: now) == 0
    assert run.calls[0] == ["launchctl", "print", f"gui/{os.getuid()}/klepa.family.core"]
    assert run.calls[-1] == ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/klepa.family.core"]


def test_label_defaults_to_legacy_core(tmp_path):
    """A watchdog agent written before instances had no --label: it still watches the unnamed Core."""
    brief_path, state_path = _files(tmp_path, T0)
    run = FakeRun()
    _main(brief_path, state_path, T0, run, FakeSend())
    assert run.calls[0] == ["launchctl", "print", f"gui/{os.getuid()}/klepa.core"]


def test_the_watchdog_sends_into_the_tab(tmp_path):
    """One-bot mode: the family bot's System tab (docs/architecture.md: Watchdog)."""
    brief_path, state_path = _files(tmp_path, T0, thread=55, mark="MARK ")
    run, send = FakeRun(), FakeSend()
    for now in (T0, T0 + 300, T0 + 600):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert send.calls == [
        ("https://api.example/bot123:SECRET-TOKEN/sendMessage", 7, "text of watchdog_hung_restarted", 55)
    ]


def test_without_the_tab_the_watchdog_marks_the_text(tmp_path):
    brief_path, state_path = _files(tmp_path, T0, thread=None, mark="MARK ")
    run, send = FakeRun(), FakeSend()
    for now in (T0, T0 + 300, T0 + 600):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert [call[2] for call in send.calls] == ["MARK text of watchdog_hung_restarted"]


def test_the_send_names_the_tab(monkeypatch):
    seen = []

    class Reply:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(request, timeout):
        seen.append(json.loads(request.data))
        return Reply()

    monkeypatch.setattr(watchdog.urllib.request, "urlopen", urlopen)
    assert watchdog._send("https://x/bot1:T/sendMessage", 7, "hi", thread=55)
    assert watchdog._send("https://x/bot1:T/sendMessage", 7, "hi")
    assert seen == [{"chat_id": 7, "text": "hi", "message_thread_id": 55}, {"chat_id": 7, "text": "hi"}]


def test_a_send_into_a_gone_tab_goes_to_the_chat_with_the_mark(tmp_path):
    """#232 M7: the owner deleted the System tab; the watchdog still reaches the owner."""
    brief_path, state_path = _files(tmp_path, T0, thread=55, mark="MARK ")
    run = FakeRun()

    class TabGone(FakeSend):
        def __call__(self, url, chat_id, text, thread=None):
            super().__call__(url, chat_id, text, thread)
            return True if thread is None else None  # None: Telegram refused it (a 400)

    send = TabGone()
    for now in (T0, T0 + 300, T0 + 600):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert [call[2:] for call in send.calls] == [
        ("text of watchdog_hung_restarted", 55),
        ("MARK text of watchdog_hung_restarted",),
    ]


def test_a_send_into_the_tab_without_an_answer_is_not_doubled(tmp_path):
    """The review of #232: a timeout may have delivered it; the next round tries again, in the tab."""
    brief_path, state_path = _files(tmp_path, T0, thread=55, mark="MARK ")
    run, send = FakeRun(), FakeSend(ok=False)
    for now in (T0, T0 + 300, T0 + 600):
        assert _main(brief_path, state_path, now, run, send) == 0
    assert [call[3] for call in send.calls] == [55]


def test_a_refused_send_says_so(monkeypatch):
    import urllib.error

    def urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)

    monkeypatch.setattr(watchdog.urllib.request, "urlopen", urlopen)
    assert watchdog._send("https://x/bot1:T/sendMessage", 7, "hi", thread=55) is None


def test_core_writes_every_threads_stack_when_asked():
    """#491: the watchdog's SIGUSR1 before a restart leaves what blocked Core's loop in core.err.log."""
    import subprocess
    import sys

    code = (
        "import os, signal, time\n"
        "from klepa_core.__main__ import stack_on_signal\n"
        "stack_on_signal()\n"
        "os.kill(os.getpid(), signal.SIGUSR1)\n"
        "time.sleep(0.2)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0
    assert "most recent call first" in done.stderr
