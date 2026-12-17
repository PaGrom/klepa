"""Stage 6: `setup --move-from` prepares a clean install from the old Klepa without taking its bot."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from fakeold import cron_job, make_old
from helpers import MEMBER, OWNER, TEST_TOKEN
from klepa_core.config import load_config
from klepa_core.setup import MOVE_STEP_NAMES, run_steps, steps, texts, ui
from klepa_core.setup.state import Progress


class Calls:
    def __init__(self):
        self.log = []

    def __call__(self, name):
        return lambda *args: self.log.append((name, args))


@pytest.fixture
def move_ctx(tmp_path, monkeypatch, fake_tg, short_dir):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home").mkdir()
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
        ctx.progress.set_answer("ports", {"api_port": 1, "proxy_port": 2, "gateway_port": 3, "bot_api_port": 4})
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
