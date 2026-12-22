"""A gateway that one worker keeps running from one live test to the next (#478, docs/architecture.md: Testing).

Starting a gateway and passing the gate took about a minute of each live test, and most of the suite's CPU. A test
that asks for `kept=True` may get the gateway the last such test left. Everything else is its own: a Core started
afresh on an empty core.db, journal and documents folder, a new fake Telegram and a new model, on the ports the
gateway knows. Core takes the running gateway through its whole gate, as after its own restart, and restarts it by
itself when the config is another one.

What a test leaves in the gateway could reach the next one. Its sessions are deleted and its chats reset, as Core
forgets one (sessions.py): without the reset the next turn would carry their last messages, which OpenClaw's Telegram
plugin remembers. A gateway is kept only after a test that passed, whose model never failed (OpenClaw then keeps away
from the provider for a while), and that left nothing under way. After any other it goes, and the next test starts one.
What stays besides: gateway.log, and what the plugin holds in memory under ids that no later test uses.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import inspect
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from helpers import query, wait_until
from klepa_core.host import reference
from klepa_core.host import runtime as rt
from klepa_core.host.gateway import NOT_LOADED

log = logging.getLogger(__name__)
FORGET = Path(__file__).with_name("forget-sessions.mjs")
STAYS = {"host", "keys"}  # of the data folder: the gateway's own, and the key the plugin signs with
QUIET_SECONDS = 1.0  # nothing under way for this long: the plugin's last word to Core is through
SETTLE_SECONDS = 15.0
STARTS_AT_ONCE = 2


@dataclass
class KeptGateway:
    label: str
    install: dict[str, Path]  # the folders of the test that started it
    runtime: rt.Runtime
    short_dir: Path
    ports: dict[str, int]
    tests: int = 0  # how many it served
    masks: list[tuple[Any, ...]] = field(default_factory=list)  # the members' agents, which its config names

    @classmethod
    def of(
        cls, cfg: Any, label: str, install: dict[str, Path], runtime: rt.Runtime, short_dir: Path, **ports: int
    ) -> KeptGateway:
        ports |= {"proxy": cfg.host.proxy_port, "gateway": cfg.host.gateway_port}
        rows = query(cfg, "SELECT person_id, k, assigned_at FROM member_mask")
        return cls(label, dict(install), runtime, short_dir, ports, masks=[tuple(row) for row in rows])


_KEPT: list[KeptGateway] = []  # this worker's, at most one: each takes some 700 MB


def take() -> KeptGateway | None:
    return _KEPT.pop() if _KEPT else None


def put(kept: KeptGateway) -> None:
    assert not _KEPT
    kept.tests += 1
    _KEPT.append(kept)


def is_kept(folder: Path) -> bool:
    return any(kept.short_dir == folder for kept in _KEPT)


async def drop() -> None:
    """The kept gateway goes: a test that starts its own comes, or the run ends."""
    kept = take()
    if kept is not None:
        await remove(kept.label, kept.short_dir)


async def remove(label: str | None, short_dir: Path | None) -> None:
    """The gateway is unloaded, if there is one still, and its socket's folder deleted."""
    target = f"gui/{os.getuid()}/{label}"
    try:
        if label is None:
            return
        await asyncio.to_thread(rt._run, ["launchctl", "bootout", target])
        await wait_until(lambda: rt._run(["launchctl", "print", target]).returncode == NOT_LOADED, timeout=30)
    finally:
        if short_dir is not None:
            shutil.rmtree(short_dir, ignore_errors=True)


def short_folder() -> Path:
    """For Core's socket: a kept gateway's plugin knows its path, so it outlives the test's `short_dir`."""
    return Path(tempfile.mkdtemp(prefix="klepa-", dir="/tmp"))


async def move_in(kept: KeptGateway, install: dict[str, Path], fake_tg: Any, service_tg: Any, model: Any) -> None:
    """The next test moves in: the folders the gateway knows, emptied of the last test's, and its ports."""
    for name in ("data_dir", "documents_dir", "token_file", "service_token_file"):
        install[name] = kept.install[name]
    inbound = install["data_dir"] / "host" / "state" / "media" / "inbound"  # what OpenClaw saved of the last test's
    left = [*inbound.iterdir()] if inbound.is_dir() else []
    for path in [*install["data_dir"].iterdir(), *install["documents_dir"].iterdir(), *left]:
        if path.parent == install["data_dir"] and path.name in STAYS:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    for server, port in ((fake_tg, "telegram"), (service_tg, "service"), (model, "model")):
        await server.move(kept.ports[port])
    fake_tg.later(kept.tests)


def restore_agents(kept: KeptGateway, core_db: Path) -> None:
    """The members keep their agents: numbered anew, they would come after the folders on the disk (standins.py)."""
    with closing(sqlite3.connect(core_db)) as conn, conn:
        conn.executemany("INSERT INTO member_mask(person_id, k, assigned_at) VALUES (?, ?, ?)", kept.masks)
        # a job's and a replay's run are named by their message's number, and OpenClaw runs a name once
        conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('host_message', ?)", (kept.tests * 10_000,))


def in_order(items: list[Any]) -> list[Any]:
    """The live tests that may take a kept gateway first, together: one that starts its own stops the kept one."""

    def takes_one(item: Any) -> bool:
        return item.path.name == "test_gateway_live.py" and "kept=True" in inspect.getsource(item.function)

    return sorted(items, key=lambda item: not takes_one(item))


@contextlib.asynccontextmanager
async def turn_to_start(folder: Path) -> AsyncIterator[Callable[[], None]]:
    """Held while a gateway starts: at most two at once, over all workers. A start is mostly work for the CPU, and with
    four at once each took up to 73 s, past Core's own limit for the first heartbeat (#359, 2026-12-22). Yields what
    ends the turn early; the end of the block does it too."""
    held: list[int] = []

    def over() -> None:
        while held:
            os.close(held.pop())  # and the lock with it

    try:
        while not held:
            for number in range(STARTS_AT_ONCE):
                handle = os.open(folder / f"start-{number}.lock", os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(handle)
                    continue
                held.append(handle)
                break
            else:
                await asyncio.sleep(0.5)
        yield over
    finally:
        over()


def tell(live: Any, model: Any, lines: int = 60) -> None:
    """What the model, Core and its gateway did, into the failed test's captured output."""
    for crash in model.crashes:
        print("the test's script for the model broke:", crash)
    for row in query(live.cfg, "SELECT at, kind, data FROM event_log ORDER BY id DESC LIMIT ?", lines)[::-1]:
        print(row["at"], row["kind"], row["data"][:200])
    log_path = reference.layout_of(live.cfg).gateway_log
    for line in (
        log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:] if log_path.exists() else []
    ):
        with contextlib.suppress(ValueError):
            record = json.loads(line)
            said = " ".join(str(value) for name, value in record.items() if name.isdigit())
            print(record.get("_meta", {}).get("date"), said[:300])


async def quiet(live: Any, model: Any) -> bool:
    """The test's turns and jobs have ended, and its model never failed: its gateway may be another test's."""
    loop = asyncio.get_running_loop()
    end = loop.time() + SETTLE_SECONDS
    quiet_since = loop.time()
    while loop.time() - quiet_since < QUIET_SECONDS:
        under_way = [name for name, is_so in (
            ("the model", model.busy), ("the host", live.state() != "RUNNING"), ("a turn or a job", _open(live.cfg)),
        ) if is_so]  # fmt: skip
        if model.failed or live.core.done() or loop.time() > end:
            why = "the model failed" if model.failed else ", ".join(under_way) or "Core ended"
            log.info("the gateway is not kept: %s", why)
            return False
        if under_way:
            quiet_since = loop.time()
        await asyncio.sleep(0.1)
    return True


async def emptied(cfg: Any, model: Any) -> bool:
    """Once Core has stopped: nothing of the test is left in the gateway that a next one could meet."""
    runtime, layout = rt.Runtime(cfg.host.runtime_dir), reference.layout_of(cfg)
    argv = [str(runtime.node), str(FORGET), str(runtime.openclaw_entry.parent)]
    env = rt.gateway_env(runtime, layout) | {"OPENCLAW_PROFILE": rt.PROFILE}
    said = ""
    with contextlib.suppress(ValueError, IndexError, OSError, subprocess.TimeoutExpired, sqlite3.Error):
        result = await asyncio.to_thread(rt._run, argv, env=env, timeout=60)
        said = (result.stdout or result.stderr)[-300:]
        left = json.loads(result.stdout.strip().split("\n")[-1])
        for path in layout.state_dir.glob("agents/*/sessions/*.deleted.*"):  # as Core removes them (sessions.py)
            path.unlink(missing_ok=True)
        if result.returncode == 0 and left == [] and not model.busy and not _undelivered(cfg):
            log.info("the gateway is kept")
            return True
    log.info("the gateway is not kept: something of the test stays in it: %s", said)
    return False


def _open(cfg: Any) -> bool:
    """A turn or a job that has not ended."""
    message = "SELECT 1 FROM host_message WHERE answered_at IS NULL AND cancelled_at IS NULL AND missed_at IS NULL"
    sqls = (message, "SELECT 1 FROM job WHERE state IN ('queued', 'running')")
    try:
        with closing(sqlite3.connect(cfg.core_db_path)) as conn:
            return any(conn.execute(sql).fetchone() for sql in sqls)
    except sqlite3.Error:  # locked: not known, so not ended (`query` would call it empty)
        return True


def _undelivered(cfg: Any) -> bool:
    """An update OpenClaw read and has not dispatched to its end: Core reads an album's parts there (ingress.py)."""
    path = reference.layout_of(cfg).state_dir / "state" / "openclaw.sqlite"
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        sql = "SELECT 1 FROM channel_ingress_events WHERE channel_id = 'telegram' AND status != 'completed'"
        return conn.execute(sql).fetchone() is not None
