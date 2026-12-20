"""The setup run's bot and member steps against a fake Telegram (installer PR 3, task 2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import tomllib
from pathlib import Path

import aiohttp
import pytest

from faketg import FakeTelegram
from helpers import SERVICE_TOKEN, TEST_TOKEN
from klepa_core.config import load_config
from klepa_core.setup import compose, pairing, steps, texts, ui
from klepa_core.setup.state import Progress
from klepa_core.telegram.client import BotApi


@pytest.fixture
def ctx_for(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir()
    agents = tmp_path / "agents"
    agents.mkdir()

    def make(answers=None, secrets=None, *, api_root="http://127.0.0.1:9", old=None):
        asker = ui.Scripted(answers or {}, secrets or {})
        ctx = steps.Context(
            instance="trial",
            ask=asker,
            progress=Progress(tmp_path / "setup.json"),
            texts=texts.Texts("en"),
            agents_dir=agents,
            old_openclaw=old,
            api_root=api_root,
            pair_code=iter(["1111", "2222", "3333"]).__next__,
            bind_code=lambda: "BINDCODE",
            pairing_seconds=5.0,
            poll_timeout=0,
        )
        return ctx, asker

    return make


def _folders(ctx, tmp_path):
    ctx.progress.set_answer("data_dir", str(tmp_path / "data"))
    ctx.progress.set_answer("documents_dir", str(tmp_path / "docs"))
    ctx.progress.set_answer("locale", "en")
    ctx.progress.set_answer("timezone", "Europe/Berlin")
    (tmp_path / "data").mkdir(mode=0o700, exist_ok=True)


async def test_bot_step_shows_the_name_and_stores_the_token(fake_tg, ctx_for, tmp_path) -> None:
    ctx, asker = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    await asyncio.to_thread(steps.bot, ctx)
    assert any("@test_bot" in line for line in asker.said)
    token_file = Path(ctx.progress.answers["token_file"])
    assert token_file.read_text() == TEST_TOKEN
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert ctx.progress.answers["bot_username"] == "test_bot"
    assert TEST_TOKEN not in (tmp_path / "setup.json").read_text()


async def test_a_fresh_bot_is_in_channel_mode_on_the_own_server(fake_tg, ctx_for, tmp_path) -> None:
    """#536: a fresh install writes channel mode, and the own Bot API server with it, before the model step loads the
    config: channel mode needs bot_api = "local" in the same file."""
    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    await asyncio.to_thread(steps.bot, ctx)
    assert (ctx.progress.answers["host_mode"], ctx.progress.answers["bot_api"]) == ("channel", "local")


def _moved(ctx, tmp_path, fake_tg, token=TEST_TOKEN):
    """An install whose family bot setup moved onto the own server: the fake plays that server, on its port."""
    from klepa_core import botapi, db

    port = int(fake_tg.url.rsplit(":", 1)[1])
    ctx.progress.set_answer(
        "ports", {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": port}
    )
    ctx.progress.set_answer("members", [{"person_id": "owner", "telegram_id": 1, "name": "A", "role": "owner"}])
    keys = tmp_path / "data" / "keys"
    keys.mkdir(mode=0o700, exist_ok=True)
    (keys / "family-bot.token").write_text(token)
    (keys / "family-bot.token").chmod(0o600)
    ctx.progress.set_answer("token_file", str(keys / "family-bot.token"))
    ctx.progress.set_answer("bot_username", "test_bot")
    ctx.progress.set_answer("bot_api", "local")
    ctx.progress.set_answer("host_mode", "channel")
    cfg = ctx.config()
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    botapi.set_mode(conn, "local", "use")
    conn.close()
    return cfg


async def test_once_the_bot_is_on_the_own_server_setup_never_calls_the_cloud_for_it(fake_tg, ctx_for, tmp_path):
    """#536: setup --from bot after the botapi step moved the bot: a call to the cloud would take the bot back from
    the own server ten minutes on, so the bot step asks the own server."""
    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root="http://127.0.0.1:9")  # the cloud: nothing listens
    _folders(ctx, tmp_path)
    _moved(ctx, tmp_path, fake_tg)
    await asyncio.to_thread(steps.bot, ctx)
    assert ctx.progress.answers["bot_username"] == "test_bot"
    assert "getMe" in fake_tg.calls


async def test_members_are_paired_through_the_own_server_once_the_bot_is_on_it(fake_tg, ctx_for, tmp_path):
    ctx, _ = ctx_for({"member_name": "Pat", "add_member": True}, api_root="http://127.0.0.1:9")
    _folders(ctx, tmp_path)
    _moved(ctx, tmp_path, fake_tg)
    fake_tg.add_text(42, "/start 1111")

    def one_more_then_stop():  # pair one member, then say no more
        ctx.ask.answers["add_member"] = False

    ctx.pair_code = lambda: one_more_then_stop() or "1111"
    await asyncio.to_thread(steps.members, ctx)
    assert [member["telegram_id"] for member in ctx.progress.answers["members"]] == [1, 42]
    assert "getUpdates" in fake_tg.calls


async def test_a_new_bot_after_the_move_is_checked_on_the_cloud_and_the_old_one_leaves(
    fake_tg, ctx_for, tmp_path, monkeypatch
):
    """Review of #567, I3: setup --from bot with another bot's token, the old bot on the own server. The new bot is
    still on the cloud; the old one leaves the own server, and Core's state says cloud, so the botapi step moves the
    new one (run_steps redoes it after --from bot)."""
    from klepa_core import botapi

    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)  # the fake is the cloud here
    _folders(ctx, tmp_path)
    cfg = _moved(ctx, tmp_path, fake_tg, token="999:OLD-TOKEN")
    given: list[str] = []
    real_give_back = botapi.give_back
    monkeypatch.setattr(
        botapi,
        "give_back",
        lambda cfg, token: given.append(token) or real_give_back(cfg, token, http=lambda *a, **k: (200, "{}")),
    )
    await asyncio.to_thread(steps.bot, ctx)
    assert given == ["999:OLD-TOKEN"]
    assert not botapi.on_own_server(cfg)
    assert Path(ctx.progress.answers["token_file"]).read_text() == TEST_TOKEN


async def test_the_bot_steps_config_loads_in_channel_mode_on_the_own_server(fake_tg, ctx_for, short_dir) -> None:
    """#536: the real bot step's answers, then the model's provider: the config PR 3a's rules accept."""
    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, short_dir)
    await asyncio.to_thread(steps.bot, ctx)
    ctx.progress.set_answer(
        "ports", {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": 8091}
    )
    ctx.progress.set_answer("members", [{"person_id": "owner", "telegram_id": 1, "name": "A", "role": "owner"}])
    ctx.progress.set_answer("provider", "anthropic")
    cfg = load_config(ctx.write_config())
    assert cfg.host is not None
    assert (cfg.host.mode, cfg.host.gateway, cfg.bot_api) == ("channel", "launchd", "local")


async def test_bot_step_stops_when_the_person_says_it_is_the_wrong_bot(fake_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for({"bot_is_right": False}, {"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    with pytest.raises(steps.StepFailed):
        await asyncio.to_thread(steps.bot, ctx)
    assert "token_file" not in ctx.progress.answers


async def test_a_refused_token_is_said_plainly(fake_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for(secrets={"bot_token": "999:WRONG"}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    with pytest.raises(steps.StepFailed, match="Telegram"):
        await asyncio.to_thread(steps.bot, ctx)


async def test_pasted_text_that_is_no_token_is_said_so(fake_tg, ctx_for, tmp_path) -> None:
    """The family trial: the clipboard held a line of the terminal, and setup said Telegram could not be reached."""
    ctx, _ = ctx_for(secrets={"bot_token": "~/second-brain main 23:24:51"}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    with pytest.raises(steps.StepFailed, match="does not look like a bot token"):
        await asyncio.to_thread(steps.bot, ctx)
    assert not fake_tg.sent


async def test_a_token_telegram_finds_no_bot_for_is_refused(fake_tg, ctx_for, tmp_path) -> None:
    """Telegram answers 404 to a token of no bot: that is the token, not the internet."""
    fake_tg.fail("getMe", status=404, description="Not Found")
    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    with pytest.raises(steps.StepFailed, match="does not know this token"):
        await asyncio.to_thread(steps.bot, ctx)


async def test_the_pasted_token_is_shown_by_its_start_and_end_only(fake_tg, ctx_for, tmp_path) -> None:
    """The owner (family trial): show part of what was pasted, so a wrong paste is seen; never all of it."""
    ctx, asker = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    await asyncio.to_thread(steps.bot, ctx)
    assert ctx.texts.get("token_pasted", masked="123:…KEN") in asker.said
    assert not any(TEST_TOKEN in line for line in asker.said)


async def test_a_token_the_old_klepa_uses_needs_a_typed_yes(fake_tg, ctx_for, tmp_path) -> None:
    old = tmp_path / "openclaw.json"
    old.write_text(json.dumps({"channels": {"telegram": {"botToken": TEST_TOKEN}}}))
    ctx, asker = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url, old=old)
    _folders(ctx, tmp_path)
    with pytest.raises(steps.StepFailed):
        await asyncio.to_thread(steps.bot, ctx)  # no "yes" given: never taken silently
    assert any("another" in line.lower() for line in asker.said)

    ctx, _ = ctx_for({"token_in_use": "yes"}, {"bot_token": TEST_TOKEN}, api_root=fake_tg.url, old=old)
    _folders(ctx, tmp_path)
    await asyncio.to_thread(steps.bot, ctx)
    assert Path(ctx.progress.answers["token_file"]).read_text() == TEST_TOKEN


async def test_a_bot_another_program_polls_needs_a_typed_yes(fake_tg, ctx_for, tmp_path) -> None:
    fake_tg.fail("getUpdates", status=409, description="Conflict: terminated by other getUpdates request")
    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    with pytest.raises(steps.StepFailed):
        await asyncio.to_thread(steps.bot, ctx)


async def test_from_bot_replaces_only_the_token_file(fake_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for(secrets={"bot_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    members = [{"person_id": "owner", "telegram_id": 5, "name": "A", "role": "owner"}]
    ctx.progress.set_answer("members", members)
    token_file = tmp_path / "data" / "keys" / "family-bot.token"
    token_file.parent.mkdir(mode=0o700)
    token_file.write_text("1:OLD")
    token_file.chmod(0o600)
    await asyncio.to_thread(steps.bot, ctx)
    assert token_file.read_text() == TEST_TOKEN
    assert ctx.progress.answers["members"] == members


async def _say_after(telegram: FakeTelegram, delay: float, *messages: tuple[int, str]) -> None:
    await asyncio.sleep(delay)
    for sender, text in messages:
        telegram.add_text(sender, text)


async def test_pairing_takes_only_the_right_code_from_a_private_chat(fake_tg) -> None:
    async with aiohttp.ClientSession() as session:
        api = BotApi(session, fake_tg.url, TEST_TOKEN)
        noise = asyncio.create_task(_say_after(fake_tg, 0.05, (7, "/start 9999"), (8, "hello"), (9, "1234")))
        fake_tg.add_text(6, "/start 1234", chat_id=-100, chat_type="group")
        found = await pairing.pair(api, code="1234", taken=set(), reply="connected", seconds=5.0, poll_timeout=0)
        await noise
    assert found == (9, "Test")
    sent = fake_tg.sent[-1]["params"]
    assert (sent["chat_id"], sent["text"]) == (9, "connected")


async def test_pairing_skips_someone_already_paired(fake_tg) -> None:
    async with aiohttp.ClientSession() as session:
        api = BotApi(session, fake_tg.url, TEST_TOKEN)
        fake_tg.add_text(5, "/start 2222")
        fake_tg.add_text(6, "/start 2222")
        found = await pairing.pair(api, code="2222", taken={5}, reply="ok", seconds=5.0, poll_timeout=0)
    assert found == (6, "Test")


async def test_pairing_expires(fake_tg) -> None:
    times = iter([0.0, 0.0, 901.0, 902.0])
    async with aiohttp.ClientSession() as session:
        api = BotApi(session, fake_tg.url, TEST_TOKEN)
        found = await pairing.pair(
            api, code="1234", taken=set(), reply="ok", seconds=900.0, poll_timeout=0, clock=lambda: next(times)
        )
    assert found is None


def test_pairing_codes_are_four_digits() -> None:
    codes = {pairing.new_code() for _ in range(50)}
    assert all(len(code) == 4 and code.isdigit() for code in codes)


async def test_members_step_pairs_the_owner_first_then_others(fake_tg, ctx_for, tmp_path) -> None:
    ctx, asker = ctx_for({"member_name": "Pat", "add_member": False}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    token_file = tmp_path / "data" / "keys" / "family-bot.token"
    token_file.parent.mkdir(mode=0o700)
    token_file.write_text(TEST_TOKEN)
    token_file.chmod(0o600)
    ctx.progress.set_answer("token_file", str(token_file))
    ctx.progress.set_answer("bot_username", "test_bot")
    fake_tg.add_text(42, "/start 1111")
    await asyncio.to_thread(steps.members, ctx)
    assert ctx.progress.answers["members"] == [
        {"person_id": "owner", "telegram_id": 42, "name": "Pat", "role": "owner"}
    ]
    assert any("t.me/test_bot?start=1111" in line for line in asker.said)


async def test_members_step_keeps_whoever_was_paired_before_a_stop(fake_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for({"add_member": False}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    ctx.progress.set_answer("token_file", str(tmp_path / "t"))
    (tmp_path / "t").write_text(TEST_TOKEN)
    owner = {"person_id": "owner", "telegram_id": 42, "name": "Pat", "role": "owner"}
    ctx.progress.set_answer("members", [owner])
    await asyncio.to_thread(steps.members, ctx)  # nothing to pair: the owner is there, nobody else wanted
    assert ctx.progress.answers["members"] == [owner]


def test_composed_config_loads_with_the_owner_first(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    answers = {
        "instance": "trial",
        "locale": "ru",
        "timezone": "Europe/Belgrade",
        "data_dir": str(data),
        "documents_dir": str(tmp_path / 'Klepa "Trial"'),
        "token_file": str(data / "keys" / "family-bot.token"),
        "service_token_file": str(data / "keys" / "service-bot.token"),
        "members": [
            {"person_id": "member2", "telegram_id": 2, "name": "B", "role": "member"},
            {"person_id": "owner", "telegram_id": 1, "name": "A", "role": "owner"},
        ],
        "ports": {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": 8091},
    }
    path = compose.write(tmp_path / "config.toml", answers)
    cfg = load_config(path)
    assert cfg.instance == "trial"
    assert [m.role for m in cfg.members] == ["owner", "member"]
    assert cfg.documents_dir == tmp_path / 'Klepa "Trial"'
    assert cfg.bot_api_port == 8091
    raw = tomllib.loads(path.read_text())
    assert "host" not in raw  # the model step adds it


def test_composed_config_carries_the_host_when_given(tmp_path, short_dir, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    data = short_dir / "data"  # the adapter's socket lives in it: a Unix socket path holds 104 bytes
    data.mkdir(mode=0o700)
    answers = {
        "instance": "trial",
        "locale": "en",
        "timezone": "UTC",
        "data_dir": str(data),
        "documents_dir": str(tmp_path / "docs"),
        "token_file": str(data / "keys" / "family-bot.token"),
        "members": [{"person_id": "owner", "telegram_id": 1, "name": "A", "role": "owner"}],
        "ports": {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": 8091},
        "provider": "openai",
        "model": "openai/gpt-5.6-terra",
    }
    cfg = load_config(compose.write(tmp_path / "config.toml", answers))
    assert cfg.host is not None
    assert cfg.host.provider == "openai"
    assert cfg.host.api_port == 19211


async def test_service_bot_step_binds_the_owners_chat(fake_tg, service_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for(
        {"bind_service_bot": True, "service_mode": "separate"}, {"service_token": SERVICE_TOKEN}, api_root=fake_tg.url
    )
    ctx.service_api_root = service_tg.url
    _folders(ctx, tmp_path)
    token_file = tmp_path / "data" / "keys" / "family-bot.token"
    token_file.parent.mkdir(mode=0o700)
    token_file.write_text(TEST_TOKEN)
    token_file.chmod(0o600)
    ctx.progress.set_answer("token_file", str(token_file))
    ctx.progress.set_answer("members", [{"person_id": "owner", "telegram_id": 42, "name": "Pat", "role": "owner"}])
    ctx.progress.set_answer(
        "ports", {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": 8091}
    )
    service_tg.add_text(42, "/start BINDCODE")
    await asyncio.to_thread(steps.service_bot, ctx)
    service_file = Path(ctx.progress.answers["service_token_file"])
    assert service_file.read_text() == SERVICE_TOKEN
    cfg = load_config(Path(ctx.progress.answers["config"]))
    assert cfg.service_token_file == service_file


async def test_service_bot_must_not_be_the_family_bot(fake_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for({"service_mode": "separate"}, secrets={"service_token": TEST_TOKEN}, api_root=fake_tg.url)
    _folders(ctx, tmp_path)
    ctx.progress.set_answer("token_file", str(tmp_path / "t"))
    (tmp_path / "t").write_text(TEST_TOKEN)
    with pytest.raises(steps.StepFailed):
        await asyncio.to_thread(steps.service_bot, ctx)


def _family_ready(ctx, tmp_path) -> None:
    _folders(ctx, tmp_path)
    token_file = tmp_path / "data" / "keys" / "family-bot.token"
    token_file.parent.mkdir(mode=0o700, exist_ok=True)
    token_file.write_text(TEST_TOKEN)
    token_file.chmod(0o600)
    ctx.progress.set_answer("token_file", str(token_file))
    ctx.progress.set_answer("members", [{"person_id": "owner", "telegram_id": 42, "name": "Pat", "role": "owner"}])
    ctx.progress.set_answer(
        "ports", {"api_port": 19211, "proxy_port": 19212, "gateway_port": 19310, "bot_api_port": 8091}
    )


async def test_service_step_one_bot_writes_in_family(fake_tg, ctx_for, tmp_path) -> None:
    """One bot (the owner, 2026-12-13): no second token, no bind code; the price is said."""
    ctx, asker = ctx_for({"service_mode": "family"}, {}, api_root=fake_tg.url)
    _family_ready(ctx, tmp_path)
    await asyncio.to_thread(steps.service_bot, ctx)
    cfg = load_config(Path(ctx.progress.answers["config"]))
    assert cfg.service_in_family
    assert ctx.texts.get("service_mode_price") in asker.said
    assert ctx.texts.get("service_in_family") in asker.said


async def test_service_step_switches_modes_cleanly(fake_tg, service_tg, ctx_for, tmp_path) -> None:
    ctx, _ = ctx_for(
        {"bind_service_bot": True, "service_mode": "separate"}, {"service_token": SERVICE_TOKEN}, api_root=fake_tg.url
    )
    ctx.service_api_root = service_tg.url
    _family_ready(ctx, tmp_path)
    service_tg.add_text(42, "/start BINDCODE")
    await asyncio.to_thread(steps.service_bot, ctx)
    ctx.ask.answers["service_mode"] = "family"  # setup again, the other answer
    await asyncio.to_thread(steps.service_bot, ctx)
    cfg = load_config(Path(ctx.progress.answers["config"]))
    assert cfg.service_in_family
    assert cfg.service_token_file == cfg.token_file
    ctx.ask.answers["service_mode"] = "separate"  # and back
    service_tg.add_text(42, "/start BINDCODE")
    await asyncio.to_thread(steps.service_bot, ctx)
    cfg = load_config(Path(ctx.progress.answers["config"]))
    assert not cfg.service_in_family
    assert cfg.service_token_file != cfg.token_file


def test_every_language_has_every_setup_text() -> None:
    english = texts.Texts("en")
    for code in ("ru", "uk", "sr"):
        other = texts.Texts(code)
        assert set(other.raw) == set(english.raw), code
        for key, line in english.raw.items():
            assert texts.fields(other.raw[key]) == texts.fields(line), (code, key)


def test_hash_helper_matches_discovery() -> None:
    assert steps.token_hash(f" {TEST_TOKEN}\n") == hashlib.sha256(TEST_TOKEN.encode()).hexdigest()


async def test_without_a_terminal_the_mode_must_be_given(fake_tg, ctx_for, tmp_path) -> None:
    """The review's I3: an old --yes script pipes the service token next; a silent default would feed it to the model
    step as its setup-token."""
    ctx, _ = ctx_for({}, {}, api_root=fake_tg.url)
    _family_ready(ctx, tmp_path)
    with pytest.raises(ui.Missing, match="--service-bot"):
        await asyncio.to_thread(steps.service_bot, ctx)


def test_a_two_bot_install_offers_two_bots_again(tmp_path, ctx_for) -> None:
    """The review's I2: setup again on a two-bot install keeps two bots unless the person says otherwise."""
    ctx, _ = ctx_for({}, {})
    assert steps.service_mode_default(ctx) == "family"
    ctx.progress.set_answer("service_token_file", str(tmp_path / "service-bot.token"))
    assert steps.service_mode_default(ctx) == "separate"
    ctx.progress.set_answer("service_in_family", True)
    assert steps.service_mode_default(ctx) == "family"


async def test_going_to_one_bot_says_the_old_token_is_left(fake_tg, service_tg, ctx_for, tmp_path) -> None:
    """#235: the second bot's token file stays; the person hears where, and that the bot may go in @BotFather."""
    ctx, asker = ctx_for(
        {"bind_service_bot": True, "service_mode": "separate"}, {"service_token": SERVICE_TOKEN}, api_root=fake_tg.url
    )
    ctx.service_api_root = service_tg.url
    _family_ready(ctx, tmp_path)
    service_tg.add_text(42, "/start BINDCODE")
    await asyncio.to_thread(steps.service_bot, ctx)
    left = ctx.progress.answers["service_token_file"]
    ctx.ask.answers["service_mode"] = "family"
    await asyncio.to_thread(steps.service_bot, ctx)
    assert ctx.texts.get("service_token_left", path=left) in asker.said


async def test_a_refused_token_leaves_one_bot_as_it_was(fake_tg, ctx_for, tmp_path) -> None:
    """#235: setup.json and the config agree while the second bot's token is refused."""
    ctx, _ = ctx_for({"service_mode": "family"}, {"service_token": TEST_TOKEN}, api_root=fake_tg.url)
    _family_ready(ctx, tmp_path)
    await asyncio.to_thread(steps.service_bot, ctx)
    ctx.ask.answers["service_mode"] = "separate"
    with pytest.raises(steps.StepFailed):  # the family bot's token: refused
        await asyncio.to_thread(steps.service_bot, ctx)
    assert ctx.progress.answers["service_in_family"] is True
    assert load_config(Path(ctx.progress.answers["config"])).service_in_family


def test_at_a_terminal_the_default_is_offered(ctx_for, tmp_path) -> None:
    """The re-review: a terminal gets the mode's default preselected; only a script must give it."""
    ctx, _ = ctx_for({}, {})
    offered = []

    class Terminal:
        def choose(self, key, options, default, *, names=None):
            offered.append((key, default))
            raise steps.StepFailed("stop here")

        def say(self, line):
            pass

    ctx.ask = Terminal()
    with pytest.raises(steps.StepFailed):
        steps.service_bot(ctx)
    assert offered == [("service_mode", "family")]
