"""The setup run's last steps and the run itself (installer PR 3, task 3)."""

from __future__ import annotations

import asyncio
import hashlib
import plistlib
import tomllib
from pathlib import Path

import pytest

from helpers import TEST_TOKEN
from klepa_core import setup
from klepa_core.config import bot_id, load_config
from klepa_core.setup import steps, texts, ui
from klepa_core.setup.state import Progress

SPEECH = b"a small speech model"
OFFERED = [("openai/gpt-6.1-sol", "GPT-6.1-Sol"), ("openai/gpt-5.6-sol", "GPT-5.6 Sol")]
CLAUDE_OFFERED = [("anthropic/claude-x-1", "Claude X 1")]


@pytest.fixture
def ready(tmp_path, short_dir, monkeypatch):
    """A context whose bots and members are done: what the model, reading, paper and start steps start from."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir()
    data = short_dir / "data"
    data.mkdir(mode=0o700)
    (data / "keys").mkdir(mode=0o700)
    for name, token in (("family-bot.token", "1:A"), ("service-bot.token", "2:B")):
        (data / "keys" / name).write_text(token)
        (data / "keys" / name).chmod(0o600)
    calls: list[tuple] = []

    def make(answers=None, secrets=None):
        asker = ui.Scripted(answers or {}, secrets or {})
        progress = Progress(tmp_path / "setup.json")
        for key, value in {
            "data_dir": str(data),
            "documents_dir": str(tmp_path / "docs"),
            "locale": "en",
            "timezone": "UTC",
            "token_file": str(data / "keys" / "family-bot.token"),
            "service_token_file": str(data / "keys" / "service-bot.token"),
            "members": [{"person_id": "owner", "telegram_id": 1, "name": "A", "role": "owner"}],
            "ports": {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": 8091},
        }.items():
            progress.set_answer(key, value)
        ctx = steps.Context(
            instance="trial",
            ask=asker,
            progress=progress,
            texts=texts.Texts("en"),
            agents_dir=tmp_path / "agents",
            old_openclaw=None,
            host_install=lambda cfg: calls.append(("host_install", cfg.host.model)),
            host_login=lambda cfg, paste: calls.append(("login", paste)) or "later",
            host_login_device=lambda cfg: calls.append(("login_device",)) or "later",
            run_attached=lambda argv: calls.append(("run", tuple(argv))) or 0,
            botapi_missing=lambda: ([], False),
            which=lambda name: f"/opt/homebrew/bin/{name}",
            download=lambda url, dest: dest.write_bytes(SPEECH) and None,
            speech_model=(len(SPEECH), hashlib.sha256(SPEECH).hexdigest()),
            programs=tmp_path / "programs",
            service_install=lambda cfg, path: calls.append(("service_install", path)),
            wait_running=lambda cfg, seconds: True,
            paper=lambda cfg: ["AAAA BBBB", "CCCC DDDD"],
            list_models=lambda cfg: OFFERED if cfg.host.provider == "openai" else CLAUDE_OFFERED,
            private_screen=lambda: True,
            clear_screen=lambda: None,
        )
        return ctx, asker

    return make, calls


KEYS = {"botapi_api_id": "12345", "botapi_api_hash": "0123456789abcdef0123456789abcdef"}


def channel(ctx):
    """What a fresh install's bot step answers (#536)."""
    ctx.progress.set_answer("host_mode", "channel")
    ctx.progress.set_answer("bot_api", "local")
    return ctx


async def test_a_fresh_setups_config_is_channel_mode_on_the_own_server(ready) -> None:
    make, _ = ready
    ctx, _ = make({"model": "claude", "model_id": "anthropic/claude-x-1"}, {"setup_token": "x"})
    steps.model(channel(ctx))
    cfg = load_config(Path(ctx.answers["config"]))
    assert cfg.host is not None
    assert cfg.bot_api == "local"


async def test_the_botapi_step_takes_the_keys_builds_the_server_and_moves_the_bot_onto_it(ready) -> None:
    make, calls = ready
    ctx, asker = make({}, KEYS)
    ctx.botapi_install = lambda cfg, path: calls.append(("botapi_install", path))
    ctx.botapi_take = lambda cfg, **kw: calls.append(("botapi_take", cfg.bot_api))
    steps.own_botapi(channel(ctx))
    assert ctx.answers.get("botapi_left_cloud") is None
    assert [call[0] for call in calls] == ["botapi_install", "botapi_take"]
    assert calls[-1] == ("botapi_take", "local")
    assert not any(KEYS["botapi_api_hash"] in line for line in asker.said)
    assert not any("later" in line.lower() for line in asker.said)  # a step of its own now, never commands to run


async def test_the_botapi_step_is_not_offered_as_optional(ready) -> None:
    make, calls = ready
    ctx, _ = make({"own_botapi": False}, KEYS)  # an answer the old question took: never asked now
    ctx.botapi_install = lambda cfg, path: calls.append(("botapi_install", path))
    ctx.botapi_take = lambda cfg, **kw: calls.append(("botapi_take",))
    steps.own_botapi(channel(ctx))
    assert ("botapi_take",) in calls


async def test_a_server_that_does_not_take_the_bot_fails_the_step(ready) -> None:
    from klepa_core import botapi

    make, _ = ready
    ctx, _ = make({}, KEYS)
    ctx.botapi_install = lambda cfg, path: None

    def refused(cfg, **kw):
        raise botapi.BotApiError("the own Bot API server does not answer")

    ctx.botapi_take = refused
    with pytest.raises(steps.StepFailed, match="does not answer"):
        steps.own_botapi(channel(ctx))


async def test_a_bot_the_own_server_refused_asks_the_keys_again_and_not_the_cloud(ready) -> None:
    """Review of #567, I1: wrong keys let the bot leave the cloud and the own server refuse it. The next run asks the
    keys anew (read_keys would pass them) and tells the take the cloud let the bot go already."""
    from klepa_core import botapi

    make, _ = ready
    ctx, asker = make({}, KEYS)
    ctx.botapi_install = lambda cfg, path: None
    takes: list[dict] = []

    def refused(cfg, **kw):
        takes.append(kw)
        raise botapi.BotRefused("the own Bot API server did not take the bot: its api_id and api_hash")

    ctx.botapi_take = refused
    with pytest.raises(steps.StepFailed, match="api_id and api_hash"):
        steps.own_botapi(channel(ctx))
    asked = asker.said.count(ctx.texts.get("botapi_keys"))
    ctx.botapi_take = lambda cfg, **kw: takes.append(kw)
    steps.own_botapi(ctx)
    assert takes == [{"left_cloud": False}, {"left_cloud": True}]
    assert asker.said.count(ctx.texts.get("botapi_keys")) == asked + 1  # the keys, asked anew
    assert ctx.answers["botapi_left_cloud"] is None
    takes.clear()
    steps.own_botapi(ctx)  # the server took the bot with them: they are not asked again
    assert asker.said.count(ctx.texts.get("botapi_keys")) == asked + 1


async def test_refused_keys_are_asked_anew_even_after_the_cloud_took_the_bot_back(ready, fake_tg) -> None:
    """Review of #569's fix: the cloud's answer to another step cleared the one mark, so the next botapi step let the
    bot go again with the same wrong keys."""
    from klepa_core import botapi

    make, _ = ready
    ctx, asker = make({}, KEYS | {"bot_token": TEST_TOKEN})
    family_bot(ctx, fake_tg)
    ctx.progress.set_answer(LEFT, None)
    ctx.botapi_install = lambda cfg, path: None
    takes: list[dict] = []

    def refused(cfg, **kw):
        takes.append(kw)
        raise botapi.BotRefused("refused", "refused")

    ctx.botapi_take = refused
    with pytest.raises(steps.StepFailed):
        await asyncio.to_thread(steps.own_botapi, ctx)
    await asyncio.to_thread(steps.bot, ctx)  # ten minutes later: the cloud has the bot
    ctx.botapi_take = lambda cfg, **kw: takes.append(kw)
    asker.said.clear()
    await asyncio.to_thread(steps.own_botapi, ctx)
    assert takes == [{"left_cloud": False}, {"left_cloud": False}]  # and must let it go again
    assert ctx.texts.get("botapi_keys") in asker.said


async def test_the_botapi_step_writes_channel_mode_for_an_install_set_up_before_it(ready) -> None:
    """Review of #567, I4: setup --from botapi on an install set up before #536: no bot_api in its config yet."""
    make, calls = ready
    ctx, _ = make({}, KEYS)
    ctx.botapi_install = lambda cfg, path: None
    ctx.botapi_take = lambda cfg, **kw: calls.append(("botapi_take", cfg.bot_api))
    steps.own_botapi(ctx)
    assert calls[-1] == ("botapi_take", "local")


async def test_from_any_step_redoes_botapi_while_the_bot_is_not_on_the_own_server(ready) -> None:
    """Review of #567, I4: an install set up before #536 has botapi done the old way; any --from moves its bot."""
    make, _ = ready
    ctx, _ = make()
    ran: list[str] = []
    every = [steps.Step(name, lambda c, name=name: ran.append(name)) for name in ("members", "model", "botapi")]
    for step in every:
        ctx.progress.mark(step.name)
    assert setup.run_steps(ctx, every, from_step="members") == 0
    assert ran == ["members", "botapi"]


async def test_from_a_step_leaves_botapi_alone_once_the_bot_is_on_the_own_server(ready) -> None:
    from klepa_core import botapi, db

    make, _ = ready
    ctx, _ = make()
    cfg = channel(ctx).config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    conn.close()
    ran: list[str] = []
    every = [steps.Step(name, lambda c, name=name: ran.append(name)) for name in ("bot", "members", "botapi")]
    for step in every:
        ctx.progress.mark(step.name)
    assert setup.run_steps(ctx, every, from_step="members") == 0
    assert ran == ["members"]
    ran.clear()
    assert setup.run_steps(ctx, every, from_step="bot") == 0  # a new bot may come: botapi moves it
    assert ran == ["bot", "botapi"]


async def test_from_start_on_an_older_install_stops_core_before_its_bot_moves(ready) -> None:
    """Re-review of #567, N2: --from start redoes botapi on an install whose bot is on the cloud; Core polls the cloud
    meanwhile, so it is stopped first, as any other --from does."""
    make, _ = ready
    ctx, _ = make()
    stopped: list[int] = []
    ctx.stop_core = lambda: stopped.append(1)
    every = [steps.Step(name, lambda c: None) for name in ("botapi", "start")]
    for step in every:
        ctx.progress.mark(step.name)
    assert setup.run_steps(ctx, every, from_step="start") == 0
    assert stopped == [1]


LEFT = "botapi_left_cloud"


@pytest.mark.parametrize("step", ["bot", "members"])
async def test_the_cloud_taking_the_family_bot_back_is_remembered(ready, fake_tg, step) -> None:
    """Re-review of #567, N3: once the cloud answers for the bot again it has it back: the botapi step's next take asks
    the cloud to let it go."""
    make, _ = ready
    ctx, _ = make({"member_name": "Pat"}, {"bot_token": TEST_TOKEN})
    family_bot(ctx, fake_tg)
    if step == "members":
        ctx.progress.set_answer("members", [])
        ctx.pair_code = lambda: "1111"
        fake_tg.add_text(42, "/start 1111")
        ctx.ask.answers["add_member"] = False
    await asyncio.to_thread(getattr(steps, step), ctx)
    assert ctx.answers[LEFT] is None


@pytest.mark.parametrize("step", ["bot", "members"])
@pytest.mark.parametrize(("status", "said"), [(401, "Unauthorized"), (400, "Bad Request: Logged out")])
async def test_a_cloud_that_does_not_have_the_bot_back_yet_is_no_wrong_token(
    ready, fake_tg, step, status, said
) -> None:
    """#569, M6 and P1: within ten minutes the cloud refuses the bot. It is not the token, and it is still away: the
    next botapi run must not ask the cloud to let it go."""
    make, _ = ready
    ctx, _ = make({}, {"bot_token": TEST_TOKEN})
    family_bot(ctx, fake_tg)
    ctx.progress.set_answer("members", [])
    for method in ("getMe", "getUpdates"):
        fake_tg.fail(method, status=status, description=said, times=50)
    with pytest.raises(steps.StepFailed) as failed:
        await asyncio.to_thread(getattr(steps, step), ctx)
    assert str(failed.value) == ctx.texts.get("botapi_cloud_later")
    assert ctx.answers[LEFT] == bot_id(TEST_TOKEN)


async def test_a_cloud_that_answered_once_has_the_bot_even_if_the_step_fails(ready, fake_tg) -> None:
    """Else the next botapi step skips the cloud's logOut, and both servers think the bot is theirs."""
    make, _ = ready
    ctx, _ = make()
    family_bot(ctx, fake_tg)
    ctx.progress.set_answer("members", [])
    ctx.pair_code = lambda: "1111"
    fake_tg.add_text(42, "/start 1111")
    fake_tg.fail("sendMessage", status=400, description="Bad Request: no", times=5)
    with pytest.raises(steps.StepFailed) as failed:
        await asyncio.to_thread(steps.members, ctx)
    assert str(failed.value) != ctx.texts.get("botapi_cloud_later")
    assert ctx.answers[LEFT] is None


async def test_a_cloud_nobody_reached_has_not_taken_the_bot_back(ready, fake_tg) -> None:
    make, _ = ready
    ctx, _ = make()
    family_bot(ctx, fake_tg)
    ctx.api_root, ctx.pairing_seconds = "http://127.0.0.1:9", 0.1  # nothing listens; the pairing rides it out
    ctx.progress.set_answer("members", [])
    with pytest.raises(steps.StepFailed) as failed:
        await asyncio.to_thread(steps.members, ctx)
    assert str(failed.value) == ctx.texts.get("pairing_expired")
    assert ctx.answers[LEFT] == bot_id(TEST_TOKEN)


def family_bot(ctx, fake_tg):
    """The family bot let go by the cloud (the fake), and refused by the own server."""
    ctx.api_root, ctx.poll_timeout = fake_tg.url, 0
    Path(ctx.answers["token_file"]).write_text(TEST_TOKEN)
    channel(ctx).progress.set_answer(LEFT, bot_id(TEST_TOKEN))


WHYS = {
    "keys_shape": {}, "server_silent": {"logs": "/l"}, "cloud_kept": {}, "refused": {},
    "build_failed": {"step": "cmake", "said": "no"}, "agent_failed": {"said": "no"},
}  # fmt: skip


@pytest.mark.parametrize("why", list(WHYS))
async def test_what_went_wrong_with_the_server_is_said_in_the_persons_language(ready, why) -> None:
    """#569, M6: the engine's own English reached the person."""
    from klepa_core import botapi

    make, _ = ready
    ctx, _ = make({}, KEYS)
    ctx.texts = texts.Texts("sr")

    def failed(cfg, path):
        raise botapi.BotApiError("in English", why, **WHYS[why])

    ctx.botapi_install = failed
    with pytest.raises(steps.StepFailed) as info:
        steps.own_botapi(channel(ctx))
    assert str(info.value) == ctx.texts.get(f"botapi_{why}", config=ctx.answers["config"], **WHYS[why])


async def test_keys_of_the_wrong_shape_are_said_so(ready) -> None:
    make, _ = ready
    ctx, _ = make({}, {"botapi_api_id": "x", "botapi_api_hash": "y"})
    with pytest.raises(steps.StepFailed) as info:
        steps.own_botapi(channel(ctx))
    assert str(info.value) == ctx.texts.get("botapi_keys_shape")


async def test_the_botapi_step_says_what_the_server_is_for_before_it_asks(ready) -> None:
    """#481: it went straight to the api_id."""
    make, _ = ready
    ctx, asker = make({}, KEYS)
    ctx.botapi_install = lambda cfg, path: None
    ctx.botapi_take = lambda cfg, **kw: None
    ctx.botapi_missing = lambda: (["cmake"], False)
    said_when_asked: list[str] = []
    secret = asker.secret
    asker.secret = lambda key: said_when_asked.extend(asker.said) or secret(key)
    steps.own_botapi(channel(ctx))
    want = ["botapi_what_for", "botapi_programs", "botapi_keys"]  # what for comes before anything is installed
    assert said_when_asked[:3] == [ctx.texts.get(key, programs="cmake") for key in want]
    assert "2 GB" in said_when_asked[0]
    assert "https://my.telegram.org" in said_when_asked[2]
    asker.said.clear()
    steps.own_botapi(ctx)  # the keys are there: nothing is asked, so nothing is explained
    assert ctx.texts.get("botapi_what_for") not in asker.said


async def test_a_server_built_already_needs_no_programs(ready, tmp_path, monkeypatch) -> None:
    from klepa_core import botapi

    make, _ = ready
    ctx, asker = make({}, KEYS)
    monkeypatch.setattr(botapi, "server_root", lambda cfg: tmp_path)
    botapi.binary(tmp_path).parent.mkdir(parents=True)
    botapi.binary(tmp_path).touch()
    ctx.botapi_missing = lambda: pytest.fail("asked what a build needs")
    ctx.botapi_install = lambda cfg, path: None
    ctx.botapi_take = lambda cfg, **kw: None
    steps.own_botapi(channel(ctx))
    assert ctx.texts.get("botapi_build") not in asker.said


async def test_the_builds_programs_come_from_homebrew_as_the_readers_do(ready) -> None:
    """#569: the step only named what to install."""
    make, calls = ready
    ctx, _ = make({}, KEYS)
    ctx.botapi_missing = lambda: (["cmake", "openssl@3"], False)
    ctx.botapi_install = lambda cfg, path: calls.append(("botapi_install",))
    ctx.botapi_take = lambda cfg, **kw: None
    steps.own_botapi(channel(ctx))
    assert calls == [("run", ("/opt/homebrew/bin/brew", "install", "cmake", "openssl@3")), ("botapi_install",)]


@pytest.mark.parametrize(
    ("missing", "brew", "code", "text"),
    [
        (([], True), True, 0, "botapi_needs_xcode"),
        ((["cmake"], True), True, 0, "botapi_needs_xcode"),  # said first: Homebrew needs them too
        ((["cmake"], False), False, 0, "botapi_no_brew"),
        ((["cmake"], False), True, 1, "brew_failed"),
    ],
)
async def test_what_setup_cannot_install_is_said_before_the_keys_are_asked(ready, missing, brew, code, text) -> None:
    make, _ = ready
    ctx, _ = make()  # no keys to give: asking for them would fail otherwise
    ctx.botapi_missing = lambda: missing
    ctx.which = lambda name: "/brew" if brew else None
    ctx.run_attached = lambda argv: code
    with pytest.raises(steps.StepFailed) as info:
        steps.own_botapi(channel(ctx))
    assert str(info.value) == ctx.texts.get(text)


async def test_chatgpt_warns_and_later_leaves_the_model_step_undone(ready) -> None:
    make, calls = ready
    ctx, asker = make({"model": "chatgpt", "chatgpt_when": "later"})
    with pytest.raises(steps.StepSkipped):
        steps.model(ctx)
    assert any("sign out" in line for line in asker.said)
    assert ("host_install", None) in calls  # no model until the person picks one the account offers
    assert ("login_device",) not in calls
    host = load_config(Path(ctx.answers["config"])).host
    assert (host.provider, host.model) == ("openai", None)


async def test_chatgpt_now_signs_in_by_the_device_code(ready) -> None:
    make, calls = ready
    ctx, _ = make({"model": "chatgpt", "chatgpt_when": "now", "model_id": "openai/gpt-6.1-sol"})
    steps.model(ctx)
    assert ("login_device",) in calls


async def test_the_person_picks_a_model_the_account_offers(ready) -> None:
    make, _ = ready
    ctx, _ = make({"model": "chatgpt", "chatgpt_when": "now", "model_id": "openai/gpt-6.1-sol"})
    ctx.list_models = lambda cfg: OFFERED
    steps.model(ctx)
    assert load_config(Path(ctx.answers["config"])).host.model == "openai/gpt-6.1-sol"


async def test_no_model_is_picked_for_the_person(ready) -> None:
    make, _ = ready
    ctx, _ = make({"model": "chatgpt", "chatgpt_when": "now"})  # `--yes` without --model-id
    with pytest.raises(ui.Missing, match="--model-id"):
        steps.model(ctx)


async def test_a_model_the_account_lacks_is_refused(ready) -> None:
    make, _ = ready
    ctx, _ = make({"model": "chatgpt", "chatgpt_when": "now", "model_id": "openai/gpt-9"})
    ctx.list_models = lambda cfg: OFFERED
    with pytest.raises(ui.Missing, match="model_id"):
        steps.model(ctx)


async def test_without_a_list_the_model_step_stays_undone(ready) -> None:
    make, _ = ready
    ctx, asker = make({"model": "chatgpt", "chatgpt_when": "now"})
    ctx.list_models = lambda cfg: []
    with pytest.raises(steps.StepSkipped):
        steps.model(ctx)
    assert load_config(Path(ctx.answers["config"])).host.model is None
    assert any("--from model" in line for line in asker.said)


async def test_a_new_provider_drops_the_model_picked_before(ready) -> None:
    make, _ = ready
    ctx, _ = make({"model": "chatgpt", "chatgpt_when": "now", "model_id": "openai/gpt-6.1-sol"})
    steps.model(ctx)
    ctx.ask = ui.Scripted({"model": "claude"}, {"setup_token": "x"})
    ctx.list_models = lambda cfg: []
    with pytest.raises(steps.StepSkipped):
        steps.model(ctx)
    host = load_config(Path(ctx.answers["config"])).host
    assert (host.provider, host.model) == ("anthropic", None)


async def test_claude_takes_the_hidden_paste(ready) -> None:
    make, calls = ready
    ctx, _ = make({"model": "claude", "model_id": "anthropic/claude-x-1"}, {"setup_token": "sk-paste"})
    steps.model(ctx)
    assert ("login", "sk-paste") in calls
    assert "sk-paste" not in Path(ctx.progress.path).read_text()
    assert load_config(Path(ctx.answers["config"])).host.provider == "anthropic"


async def test_reading_installs_the_programs_and_the_checked_speech_model(ready) -> None:
    make, calls = ready
    ctx, _ = make({"reading": True, "model": "claude"})
    steps.reading(ctx)
    assert ("run", ("/opt/homebrew/bin/brew", "install", "whisper-cpp", "ffmpeg", "poppler")) in calls
    model = Path(ctx.answers["whisper_model"])
    assert model.read_bytes() == SPEECH
    assert model.parent == ctx.programs / "models"
    raw = tomllib.loads(Path(ctx.answers["config"]).read_text())
    assert raw["processing"]["whisper_model"] == str(model)


async def test_reading_refuses_a_wrong_speech_model(ready) -> None:
    make, _ = ready
    ctx, _ = make({"reading": True})
    ctx.download = lambda url, dest: dest.write_bytes(b"something else") and None
    with pytest.raises(steps.StepFailed):
        steps.reading(ctx)
    assert "whisper_model" not in ctx.answers
    assert not list((ctx.programs / "models").glob("*.bin"))


async def test_reading_keeps_a_speech_model_already_there(ready) -> None:
    make, _ = ready
    ctx, _ = make({"reading": True})
    (ctx.programs / "models").mkdir(parents=True)
    (ctx.programs / "models" / steps.SPEECH_MODEL_NAME).write_bytes(SPEECH)
    ctx.download = lambda url, dest: pytest.fail("downloaded again")
    steps.reading(ctx)
    assert ctx.answers["whisper_model"].endswith(steps.SPEECH_MODEL_NAME)


async def test_reading_skipped_says_so_and_installs_nothing(ready) -> None:
    make, calls = ready
    ctx, asker = make({"reading": False})
    steps.reading(ctx)
    assert not [call for call in calls if call[0] == "run"]
    assert "whisper_model" not in ctx.answers
    assert any("voice" in line.lower() for line in asker.said)


async def test_reading_without_homebrew_stops_with_the_hint(ready) -> None:
    make, _ = ready
    ctx, _ = make({"reading": True})
    ctx.which = lambda name: None
    with pytest.raises(steps.StepFailed, match=r"brew\.sh"):
        steps.reading(ctx)


async def test_paper_shows_the_lines(ready) -> None:
    make, _ = ready
    ctx, asker = make({"paper_written": True})
    ctx.write_config()
    steps.paper(ctx)
    assert "AAAA BBBB" in asker.said


async def test_start_installs_the_service_and_waits_for_the_gateway(ready) -> None:
    make, calls = ready
    ctx, asker = make({"model": "claude", "model_id": "anthropic/claude-x-1"}, {"setup_token": "x"})
    steps.model(ctx)
    ctx.progress.mark("model")
    steps.start(ctx)
    assert ("service_install", Path(ctx.answers["config"])) in calls
    assert any("@" in line or "Telegram" in line for line in asker.said)


async def test_start_reports_a_gateway_that_did_not_come_up(ready) -> None:
    make, _ = ready
    ctx, _ = make({"model": "claude", "model_id": "anthropic/claude-x-1"}, {"setup_token": "x"})
    steps.model(ctx)
    ctx.progress.mark("model")
    ctx.wait_running = lambda cfg, seconds: False
    with pytest.raises(steps.StepFailed):
        steps.start(ctx)


async def test_start_waits_for_the_model_step(ready) -> None:
    make, calls = ready
    ctx, _ = make()
    ctx.write_config()
    with pytest.raises(steps.StepSkipped):
        steps.start(ctx)
    assert not [call for call in calls if call[0] == "service_install"]


def _run_ctx(tmp_path, said):
    asker = ui.Scripted({}, {})
    asker.say = said.append  # type: ignore[method-assign]
    return steps.Context(
        instance="trial", ask=asker, progress=Progress(tmp_path / "setup.json"), texts=texts.Texts("en")
    )


async def test_the_run_resumes_where_it_stopped(tmp_path) -> None:
    order: list[str] = []
    said: list[str] = []

    def step(name, stop=False):
        def run(ctx):
            order.append(name)
            if stop:
                raise KeyboardInterrupt

        return steps.Step(name, run)

    ctx = _run_ctx(tmp_path, said)
    code = setup.run_steps(ctx, (step("a"), step("b", stop=True), step("c")))
    assert code == 130
    assert ctx.progress.done("a")
    assert not ctx.progress.done("b")
    order.clear()
    code = setup.run_steps(ctx, (step("a"), step("b"), step("c")))
    assert code == 0
    assert order == ["b", "c"]


async def test_a_finished_setup_changes_nothing(tmp_path) -> None:
    ran: list[str] = []

    def run(ctx):
        ran.append("x")

    said: list[str] = []
    ctx = _run_ctx(tmp_path, said)
    ctx.progress.mark("a")
    assert setup.run_steps(ctx, (steps.Step("a", run),)) == 0
    assert ran == []
    assert any("already" in line for line in said)


async def test_from_redoes_one_step(tmp_path) -> None:
    ran: list[str] = []

    def step(name):
        def run(ctx):
            ran.append(name)

        return steps.Step(name, run)

    ctx = _run_ctx(tmp_path, [])
    for name in ("a", "b", "c"):
        ctx.progress.mark(name)
    assert setup.run_steps(ctx, (step("a"), step("b"), step("c")), from_step="b") == 0
    assert ran == ["b"]


async def test_a_skipped_step_is_named_at_the_end_and_the_rest_runs(tmp_path) -> None:
    ran: list[str] = []

    def later(ctx):
        raise steps.StepSkipped

    def other(ctx):
        ran.append("other")

    said: list[str] = []
    ctx = _run_ctx(tmp_path, said)
    code = setup.run_steps(ctx, (steps.Step("model", later), steps.Step("other", other)))
    assert code == 0
    assert ran == ["other"]
    assert not ctx.progress.done("model")
    assert any("--from model" in line for line in said)


async def test_a_failed_step_stops_the_run_with_its_text(tmp_path) -> None:
    def broken(ctx):
        raise steps.StepFailed("the reason")

    said: list[str] = []
    ctx = _run_ctx(tmp_path, said)
    assert setup.run_steps(ctx, (steps.Step("a", broken),)) == 1
    assert "the reason" in said


def test_step_names_match_the_steps() -> None:
    assert tuple(step.name for step in steps.STEPS) == setup.STEP_NAMES


def test_an_instance_another_install_uses_is_refused(tmp_path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    args = ["/py", "-m", "klepa_core", "run", "--config", "/x/config.toml"]
    plist = {"Label": "klepa.family.core", "ProgramArguments": args}
    (agents / "klepa.family.core.plist").write_bytes(plistlib.dumps(plist))
    with pytest.raises(steps.StepFailed):
        setup.choose_instance(ui.Scripted({"instance": "family"}, {}), texts.Texts("en"), agents, tmp_path / "programs")
    assert setup.choose_instance(ui.Scripted({}, {}), texts.Texts("en"), agents, tmp_path / "programs") != "family"


def test_an_instance_with_its_own_unfinished_setup_resumes(tmp_path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir()
    (tmp_path / "programs" / "family").mkdir(parents=True)
    (tmp_path / "programs" / "family" / "setup.json").write_text("{}")
    args = ["/py", "-m", "klepa_core", "run", "--config", "/x/config.toml"]
    (agents / "klepa.family.core.plist").write_bytes(
        plistlib.dumps({"Label": "klepa.family.core", "ProgramArguments": args})
    )
    chosen = setup.choose_instance(
        ui.Scripted({"instance": "family"}, {}), texts.Texts("en"), agents, tmp_path / "programs"
    )
    assert chosen == "family"


def test_a_run_with_yes_prints_what_it_says(capsys) -> None:
    asker = ui.Scripted({}, {}, echo=True)
    asker.say("a line")
    assert capsys.readouterr().out == "a line\n"


async def test_paper_makes_the_signing_key_in_one_bot_mode(ready) -> None:
    """The family trial: with one bot nothing had made the key, and paper stopped with KeyFileError."""
    make, _ = ready
    ctx, asker = make({"paper_written": True})
    ctx.progress.set_answer("service_in_family", True)
    ctx.progress.set_answer("service_token_file", None)
    ctx.paper = steps.paper_lines  # the real one, not the fixture's
    ctx.write_config()
    steps.paper(ctx)
    assert ctx.config().signing_key_path.exists()
    assert len([line for line in asker.said if line.strip()]) > 3


@pytest.mark.parametrize("answer", [{"instance": "new"}, {"instance": "family"}])
def test_an_installs_command_never_sets_up_another(monkeypatch, tmp_path, answer):
    """Review of #464: its agents would run this install's Python, which this install's next upgrade removes."""
    from klepa_core import setup
    from klepa_core.setup import texts, ui
    from klepa_core.setup.steps import StepFailed

    monkeypatch.setenv("KLEPA_INSTANCE", "test")
    where = (texts.Texts("en"), tmp_path / "agents", tmp_path / "programs")
    with pytest.raises(StepFailed, match=f"--instance {answer['instance']}"):
        setup.choose_instance(ui.Scripted(answer, {}), *where)
    assert setup.choose_instance(ui.Scripted({}, {}), *where) == "test"  # its own name is the one offered
