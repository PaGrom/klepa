"""The final review's findings on the setup run, each pinned (installer PR 3)."""

from __future__ import annotations

import plistlib
import signal
import time
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from klepa_core import setup
from klepa_core.setup import steps, texts, ui
from klepa_core.setup.state import Progress
from klepa_core.telegram.client import Ambiguous


def _ctx(tmp_path, asker=None, **kw):
    return steps.Context(
        instance="trial",
        ask=asker or ui.Scripted({}, {}),
        progress=Progress(tmp_path / "setup.json"),
        texts=texts.Texts("en"),
        **kw,
    )


def test_a_terminal_question_works_inside_the_run(tmp_path) -> None:
    """C1: questionary runs its own event loop; a step must not ask from inside another one."""
    got: list[str] = []
    with create_pipe_input() as keys:
        keys.send_text("\x7f" * 3 + "Europe/Paris\r")  # the default is there to edit
        asker = ui.Terminal(lambda key: key, input=keys, output=DummyOutput())
        ctx = _ctx(tmp_path, asker)
        code = setup.run_steps(ctx, (steps.Step("q", lambda c: got.append(c.ask.text("timezone", "UTC"))),))
    assert code == 0
    assert got == ["Europe/Paris"]


def test_ctrl_c_stops_a_blocking_step_at_once(tmp_path) -> None:
    """I3: the first Ctrl-C ends a step that is downloading or waiting, and nothing after it runs."""
    ran: list[str] = []

    def blocking(ctx):
        signal.raise_signal(signal.SIGINT)
        time.sleep(0.5)
        ran.append("finished")

    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        code = setup.run_steps(_ctx(tmp_path), (steps.Step("a", blocking), steps.Step("b", lambda c: ran.append("b"))))
    finally:
        signal.signal(signal.SIGINT, previous)
    assert code == 130
    assert ran == []


def _plist(agents: Path, name: str) -> None:
    args = ["/py", "-m", "klepa_core", "run", "--config", f"/x/{name}.toml"]
    plist = {"Label": f"klepa.{name}.core", "ProgramArguments": args}
    (agents / f"klepa.{name}.core.plist").write_bytes(plistlib.dumps(plist))


def test_the_default_name_is_the_setup_this_mac_already_has(tmp_path, monkeypatch) -> None:
    """I2: a re-run without --instance finds its own finished setup, never starts family2."""
    agents = tmp_path / "agents"
    agents.mkdir()
    _plist(agents, "family")
    (tmp_path / "programs" / "family").mkdir(parents=True)
    (tmp_path / "programs" / "family" / "setup.json").write_text("{}")
    monkeypatch.delenv("KLEPA_INSTANCE", raising=False)
    chosen = setup.choose_instance(ui.Scripted({}, {}), texts.Texts("en"), agents, tmp_path / "programs")
    assert chosen == "family"


def test_from_on_a_started_install_stops_core_and_starts_it_again(tmp_path) -> None:
    """I4: a redo on a running Klepa stops Core first (one poller per bot) and the start step runs again."""
    calls: list[str] = []
    ctx = _ctx(tmp_path, stop_core=lambda: calls.append("stop"))
    for name in ("bot", "members", "start"):
        ctx.progress.mark(name)
    order = (
        steps.Step("bot", lambda c: calls.append("bot")),
        steps.Step("members", lambda c: calls.append("members")),
        steps.Step("start", lambda c: calls.append("start")),
    )
    assert setup.run_steps(ctx, order, from_step="bot") == 0
    assert calls == ["stop", "bot", "start"]


def test_from_before_start_stops_nothing(tmp_path) -> None:
    calls: list[str] = []
    ctx = _ctx(tmp_path, stop_core=lambda: calls.append("stop"))
    ctx.progress.mark("bot")
    assert setup.run_steps(ctx, (steps.Step("bot", lambda c: calls.append("bot")),), from_step="bot") == 0
    assert calls == ["bot"]


def test_an_unexpected_error_ends_with_the_resume_hint(tmp_path) -> None:
    """I5: a timeout or a host error is said plainly, with how to go on, never a bare traceback."""
    said: list[str] = []
    asker = ui.Scripted({}, {})
    asker.say = said.append  # type: ignore[method-assign]

    def broken(ctx):
        raise Ambiguous("getMe: TimeoutError")

    assert setup.run_steps(_ctx(tmp_path, asker), (steps.Step("a", broken),)) == 1
    assert any("TimeoutError" in line for line in said)
    assert any("--instance trial" in line for line in said)
    assert not Progress(tmp_path / "setup.json").done("a")


def test_paper_lines_never_go_to_a_screen_that_is_not_private(tmp_path, capsys) -> None:
    """I6: under --yes or a pipe the key's lines are not printed; the step stays to do at a terminal."""
    asker = ui.Scripted({}, {}, echo=True)
    ctx = _ctx(tmp_path, asker, private_screen=lambda: False, paper=lambda cfg: ["SECRET LINE"])
    ctx.config = lambda: None  # type: ignore[assignment,method-assign]
    with pytest.raises(steps.StepSkipped):
        steps.paper(ctx)
    assert "SECRET LINE" not in capsys.readouterr().out
    assert "SECRET LINE" not in asker.said


def test_paper_lines_are_cleared_after_the_person_wrote_them(tmp_path) -> None:
    shown: list[str] = []
    asker = ui.Scripted({"paper_written": True}, {})
    asker.say = shown.append  # type: ignore[method-assign]
    cleared: list[bool] = []
    ctx = _ctx(
        tmp_path,
        asker,
        private_screen=lambda: True,
        paper=lambda cfg: ["SECRET LINE"],
        clear_screen=lambda: cleared.append(True),
    )
    ctx.config = lambda: None  # type: ignore[assignment,method-assign]
    steps.paper(ctx)
    assert "SECRET LINE" in shown
    assert cleared == [True]


async def test_pairing_rides_out_a_dropped_poll(fake_tg) -> None:
    """I5: a server error during the 15 minutes is tried again, not a traceback."""
    import aiohttp

    from helpers import TEST_TOKEN
    from klepa_core.setup import pairing
    from klepa_core.telegram.client import BotApi

    fake_tg.fail("getUpdates", status=500, times=2)
    fake_tg.add_text(9, "/start 4321")
    async with aiohttp.ClientSession() as session:
        api = BotApi(session, fake_tg.url, TEST_TOKEN)
        found = await pairing.pair(
            api, code="4321", taken=set(), reply="ok", seconds=5.0, poll_timeout=0, retry_seconds=0
        )
    assert found == (9, "Test")


def test_a_terminal_choice_shows_the_names_it_was_given() -> None:
    shown: list[str] = []

    class Question:
        def ask(self):
            return "openai/gpt-5.6-sol"

    class Stub:
        @staticmethod
        def Choice(title, value):
            shown.append(title)
            return value

        @staticmethod
        def Style(rules):
            return rules

        @staticmethod
        def select(*args, **kwargs):
            return Question()

    asker = ui.Terminal(lambda key: key)
    asker.q = Stub
    names = {"openai/gpt-5.6-sol": "GPT-5.6 Sol"}
    assert asker.choose("model_id", tuple(names), "openai/gpt-5.6-sol", names=names) == "openai/gpt-5.6-sol"
    assert shown == ["GPT-5.6 Sol"]


def test_the_highlight_follows_the_arrow_and_does_not_stay_on_the_default() -> None:
    """#479: the default kept its reverse video, so two items looked chosen."""
    import io
    import re

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    with create_pipe_input() as keys:
        todo = ["\x1b[B", "\r"]  # down, then Enter: each once the screen before it is drawn

        class Screen(io.StringIO):
            def flush(self) -> None:
                super().flush()
                if todo and self.getvalue().count("»") > 2 - len(todo):
                    keys.send_text(todo.pop(0))

        screen = Screen()
        output = Vt100_Output(screen, lambda: Size(rows=24, columns=80), term="xterm")
        asker = ui.Terminal(lambda key: key, input=keys, output=output)
        names = {"en": "First", "ru": "Second", "uk": "Third"}
        assert asker.choose("locale", tuple(names), "en", names=names) == "ru"
    runs = re.findall(r"\x1b\[([0-9;]*)m([^\x1b]*)", screen.getvalue())
    reversed_ = [text.strip() for codes, text in runs if "7" in codes.split(";")]
    assert reversed_ == ["»", "»"]  # on the default at first, then on the item below: never on a name
