"""Stage 6: `setup --move-from` prepares a clean install from the old Klepa without taking its bot."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fakeold import cron_job, make_old
from helpers import MEMBER, OWNER, TEST_TOKEN
from klepa_core.config import load_config
from klepa_core.host.runtime import HostRuntimeError
from klepa_core.setup import MOVE_STEP_NAMES, discover, run_steps, steps, texts, ui
from klepa_core.setup.state import Progress


class Calls:
    def __init__(self):
        self.log = []

    def __call__(self, name):
        return lambda *args, **kwargs: self.log.append((name, (*args, kwargs) if kwargs else args))


@pytest.fixture
def move_ctx(tmp_path, monkeypatch, fake_tg, short_dir):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(discover, "mac_locale", lambda: "en")  # `defaults` is macOS's; CI also runs on Linux
    (tmp_path / "agents").mkdir()
    old = make_old(
        tmp_path / "old", jobs=[cron_job("pills", "30 10 * * *", to=OWNER, tz="Europe/Berlin")], allow=[OWNER, MEMBER],
        token=TEST_TOKEN, workspace_files={"USER.md": "notes"}, primary="openai/gpt-test",
    )  # fmt: skip
    fake_tg.chats[MEMBER] = {"id": MEMBER, "type": "private", "first_name": "Second"}
    calls = Calls()

    def make(answers=None, documents=None):
        asker = ui.Scripted(
            {"timezone": "Europe/Berlin", "data_dir": str(short_dir / "d"),
             "documents_dir": str(documents or tmp_path / "docs"), "move_owner": str(OWNER), "reading": False,
             **(answers or {})},
            {"botapi_api_id": "12345", "botapi_api_hash": "0123456789abcdef0123456789abcdef"},
        )  # fmt: skip
        ctx = steps.Context(
            instance="trial", ask=asker, progress=Progress(tmp_path / "setup.json"), texts=texts.Texts("en"),
            agents_dir=tmp_path / "agents", old_openclaw=None, api_root=fake_tg.url, move_from=old,
            is_mac=lambda: True, host_install=calls("host_install"), service_install=calls("service_install"),
            botapi_install=calls("botapi_install"), import_vault=calls("import_vault"),
            private_screen=lambda: False,
        )  # fmt: skip
        ctx.progress.set_answer(
            "ports", {"api_port": 18101, "proxy_port": 18102, "gateway_port": 18103, "bot_api_port": 18104}
        )
        ctx.progress.set_answer("locale", "en")
        return ctx, asker

    return make, old, calls, fake_tg


def run_all(ctx):
    return run_steps(ctx, steps.MOVE_STEPS)


async def test_move_setup_never_writes_the_token(move_ctx, tmp_path) -> None:
    make, _, _, _ = move_ctx
    ctx, asker = make()
    assert await asyncio.to_thread(run_all, ctx) == 0, asker.said
    assert not Path(ctx.answers["token_file"]).exists()
    assert ctx.answers["bot_username"] == "test_bot"
    assert TEST_TOKEN not in (tmp_path / "setup.json").read_text()
    assert not any(TEST_TOKEN in line or "0123456789abcdef0123456789abcdef" in line for line in asker.said)


async def test_members_come_from_the_old_allow_list(move_ctx) -> None:
    make, _, _, telegram = move_ctx
    ctx, _ = make()
    assert await asyncio.to_thread(run_all, ctx) == 0
    members = [(m["person_id"], m["telegram_id"], m["name"], m["role"]) for m in ctx.answers["members"]]
    assert members == [("owner", OWNER, "Test", "owner"), ("member2", MEMBER, "Second", "member")]
    assert "getUpdates" not in telegram.calls


async def test_move_setup_never_starts_core(move_ctx) -> None:
    make, _, calls, _ = move_ctx
    ctx, _ = make()
    assert await asyncio.to_thread(run_all, ctx) == 0
    assert [name for name, _ in calls.log] == ["host_install", "botapi_install", "import_vault"]
    assert "start" not in MOVE_STEP_NAMES
    cfg = load_config(Path(ctx.answers["config"]))
    assert (cfg.bot_api, cfg.host.mode, cfg.host.provider, cfg.service_in_family) == (
        "local",
        "channel",
        "openai",
        True,
    )


async def test_documents_inside_the_old_vault_are_refused(move_ctx) -> None:
    make, old, _, _ = move_ctx
    vault = json.loads((old / "openclaw.json").read_text())["agents"]["defaults"]["workspace"]
    ctx, asker = make(documents=Path(vault) / "Documents")
    assert await asyncio.to_thread(run_all, ctx) == 1
    assert not ctx.progress.done("prepare")
    assert any("workspace" in line for line in asker.said)


async def test_prepare_imports_and_drafts_the_move_file(move_ctx) -> None:
    make, old, calls, _ = move_ctx
    ctx, asker = make()
    assert await asyncio.to_thread(run_all, ctx) == 0
    [(_, (_, root))] = [call for call in calls.log if call[0] == "import_vault"]
    assert root == Path(json.loads((old / "openclaw.json").read_text())["agents"]["defaults"]["workspace"])
    move_file = Path(ctx.answers["data_dir"]) / "move.json"
    assert move_file.stat().st_mode & 0o777 == 0o600
    assert json.loads(move_file.read_text())["jobs"][0]["job_id"] == "pills"
    assert any("--check" in line for line in asker.said)


class Reached(Exception):
    pass


def test_the_gateway_installs_without_the_token_file(tmp_path, short_dir, make_config) -> None:
    """Final review C2: on this path the token file is written only at the move; the host's own token takes the
    bot's id from the old token held in memory."""
    from helpers import BASE_CONFIG, with_host
    from klepa_core.host import install as host

    allow = ("chatgpt.com:443", "auth.openai.com:443")
    cfg = make_config(text=with_host(BASE_CONFIG, short_dir / "s.sock", 1, 2, allow=allow, gateway="launchd",
                                     model="openai/gpt-test"))  # fmt: skip
    cfg.token_file.unlink()

    def stop(*args, **kwargs):
        raise Reached

    with pytest.raises((Reached, HostRuntimeError)):  # off a Mac the pinned Node is refused, after the token
        host.install(cfg, bot="123", run=stop, fetch=stop, say=lambda line: None)
    assert cfg.host_token_path.exists()


async def test_the_model_step_gives_the_old_bots_id(move_ctx) -> None:
    make, _, calls, _ = move_ctx
    ctx, _ = make()
    assert await asyncio.to_thread(run_all, ctx) == 0
    [(_, args)] = [call for call in calls.log if call[0] == "host_install"]
    assert args[1] == {"bot": TEST_TOKEN.split(":")[0]}


def test_setup_again_goes_on_with_the_move_steps(tmp_path, monkeypatch) -> None:
    """Final review I8: `setup --from <step>` on a move install keeps to the move's steps, never pairing or starting."""
    from klepa_core import instance
    from klepa_core.setup import run as setup_run

    monkeypatch.setattr(instance, "PROGRAMS_HOME", tmp_path / "programs")
    monkeypatch.setattr(discover, "mac_locale", lambda: "en")
    progress = Progress(tmp_path / "programs" / "trial" / "setup.json")
    progress.set_answer("move_from", str(tmp_path / "old"))
    seen = {}

    def fake_run_steps(ctx, chosen, from_step=None):
        seen["names"], seen["move_from"] = [step.name for step in chosen], ctx.move_from
        return 0

    monkeypatch.setattr("klepa_core.setup.run_steps", fake_run_steps)
    monkeypatch.setattr("klepa_core.setup.choose_instance", lambda *args: "trial")
    args = __import__("argparse").Namespace(
        instance="trial", data_dir=None, documents_dir=None, timezone=None, model=None, model_id=None, reading=None,
        service_bot=None, yes=True, from_step="old-members", move_from=None,
    )  # fmt: skip
    assert setup_run(args) == 0
    assert seen == {"names": list(MOVE_STEP_NAMES), "move_from": tmp_path / "old"}


async def test_prepare_stops_when_the_old_workspace_is_not_there(move_ctx) -> None:
    """Final review I6: a workspace not mounted is not an empty archive."""
    import shutil

    make, old, calls, _ = move_ctx
    shutil.rmtree(json.loads((old / "openclaw.json").read_text())["agents"]["defaults"]["workspace"])
    ctx, _ = make()
    assert await asyncio.to_thread(run_all, ctx) == 1
    assert "import_vault" not in [name for name, _ in calls.log]


async def test_the_move_asks_the_family_language(move_ctx) -> None:
    """The rehearsal (#414): the Mac's first language is not the family's; a move asks, the Mac's as the default."""
    make, _, _, _ = move_ctx
    ctx, _ = make({"locale": "ru"})
    assert await asyncio.to_thread(run_all, ctx) == 0
    assert load_config(Path(ctx.answers["config"])).locale.code == "ru"
    ctx, _ = make()
    assert await asyncio.to_thread(run_all, ctx) == 0
    assert ctx.answers["locale"] == "en"  # no answer: the Mac's


def test_the_owner_and_the_language_can_be_given_as_flags(tmp_path, monkeypatch) -> None:
    """#404: `setup --move-from --yes` needs the owner, and #414 the language, without a terminal."""
    from klepa_core import instance
    from klepa_core.__main__ import _parser as build_parser
    from klepa_core.setup import run as setup_run

    monkeypatch.setattr(instance, "PROGRAMS_HOME", tmp_path / "programs")
    monkeypatch.setattr(discover, "mac_locale", lambda: "en")
    seen = {}

    def fake_run_steps(ctx, chosen, from_step=None):
        seen["owner"] = ctx.ask.choose("move_owner", (str(OWNER), str(MEMBER)), None)
        seen["locale"] = ctx.ask.choose("locale", discover.LOCALES, "en")
        return 0

    monkeypatch.setattr("klepa_core.setup.run_steps", fake_run_steps)
    monkeypatch.setattr("klepa_core.setup.choose_instance", lambda *args: "trial")
    args = build_parser().parse_args(
        ["setup", "--instance", "trial", "--yes", "--move-from", str(tmp_path / "old"),
         "--move-owner", str(OWNER), "--locale", "ru"]
    )  # fmt: skip
    assert setup_run(args) == 0
    assert seen == {"owner": str(OWNER), "locale": "ru"}


async def test_a_rerun_of_checks_keeps_the_chosen_language_and_writes_it(move_ctx, monkeypatch) -> None:
    """Review of #415: `setup --from checks` without `--locale` keeps the family's language, not the Mac's; a language
    changed on a prepared install reaches its config at once."""
    make, _, _, _ = move_ctx
    ctx, _ = make({"locale": "ru"})
    assert await asyncio.to_thread(run_all, ctx) == 0
    ctx, _ = make()
    ctx.progress.set_answer("locale", "ru")
    await asyncio.to_thread(steps.checks, ctx)
    assert ctx.answers["locale"] == "ru"
    ctx, _ = make({"locale": "uk"})
    await asyncio.to_thread(steps.checks, ctx)
    assert load_config(Path(ctx.answers["config"])).locale.code == "uk"


async def test_a_first_move_takes_the_macs_language_by_default(move_ctx, monkeypatch) -> None:
    make, _, _, _ = move_ctx
    monkeypatch.setattr(discover, "mac_locale", lambda: "sr")
    ctx, _ = make()
    ctx.progress.answers.pop("locale")
    await asyncio.to_thread(steps.checks, ctx)
    assert ctx.answers["locale"] == "sr"


def test_the_move_flags_without_a_move_are_refused(tmp_path, monkeypatch, capsys) -> None:
    from klepa_core import instance
    from klepa_core.__main__ import _parser
    from klepa_core.setup import run as setup_run

    monkeypatch.setattr(instance, "PROGRAMS_HOME", tmp_path / "programs")
    monkeypatch.setattr(discover, "mac_locale", lambda: "en")
    monkeypatch.setattr("klepa_core.setup.choose_instance", lambda *args: "trial")
    monkeypatch.setattr("klepa_core.setup.run_steps", lambda *args: 0)
    args = _parser().parse_args(["setup", "--instance", "trial", "--yes", "--locale", "ru"])
    assert setup_run(args) == 2
    assert "--move-from" in capsys.readouterr().err


async def test_a_rerun_of_checks_keeps_the_installs_ports(move_ctx, monkeypatch) -> None:
    """Re-review of #415: its own services hold its ports, so a rerun that looked for free ones again would write
    other ports into the config than the running services use."""
    make, _, _, _ = move_ctx
    ctx, _ = make()
    assert await asyncio.to_thread(run_all, ctx) == 0
    monkeypatch.setattr(discover, "free_ports", lambda start, taken, count: [start + 500])
    ctx, _ = make({"locale": "ru"})
    await asyncio.to_thread(steps.checks, ctx)
    assert ctx.answers["ports"] == {
        "api_port": 18101,
        "proxy_port": 18102,
        "gateway_port": 18103,
        "bot_api_port": 18104,
    }


async def test_an_old_chatgpt_model_of_any_openai_provider_makes_chatgpt_the_default(move_ctx) -> None:
    """#397: OpenClaw may name the ChatGPT sign-in's provider openai-codex, not only openai."""
    make, old, _, _ = move_ctx
    path = Path(old) / "openclaw.json"
    config = json.loads(path.read_text())
    config["agents"]["defaults"]["model"]["primary"] = "openai-codex/gpt-test"
    path.write_text(json.dumps(config))
    ctx, _ = make()
    await asyncio.to_thread(run_all, ctx)
    assert ctx.progress.answers["provider"] == "openai"
