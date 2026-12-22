"""A gateway that one worker keeps running from one live test to the next (#478, docs/architecture.md: Testing).

Starting a gateway and passing the gate took about a minute of each live test, and most of the suite's CPU. A test
that asks for `kept=True` may get the gateway the last such test left. Everything else is its own: a Core started
afresh on an empty core.db, journal and documents folder, a new fake Telegram and a new model, on the ports the
gateway knows. Core takes the running gateway through its whole gate, as after its own restart, and restarts it by
itself when the config is another one.

What a test leaves in the gateway is what could reach the next one: its sessions are deleted, and a gateway is kept
only after a test that passed and left nothing under way. After any other it goes, and the next test starts one.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from helpers import query
from klepa_core.host import reference
from klepa_core.host import runtime as rt

log = logging.getLogger(__name__)
FORGET = Path(__file__).with_name("forget-sessions.mjs")
STAYS = {"host", "keys"}  # of the data folder: the gateway's own, and the key the plugin signs with
QUIET_SECONDS = 1.0  # nothing under way for this long: the plugin's last word to Core is through
SETTLE_SECONDS = 15.0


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


async def drop() -> None:
    """The kept gateway goes: a test that starts its own comes, or the run ends."""
    kept = take()
    if kept is not None:
        await gone(kept.label)
        shutil.rmtree(kept.short_dir, ignore_errors=True)


async def gone(label: str) -> None:
    from helpers import wait_until

    target = f"gui/{os.getuid()}/{label}"
    await asyncio.to_thread(rt._run, ["launchctl", "bootout", target])
    await wait_until(lambda: rt._run(["launchctl", "print", target]).returncode != 0, timeout=30)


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


def tell(live: Any, lines: int = 60) -> None:
    """What Core and its gateway did, into the failed test's captured output."""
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


async def settled(live: Any, model: Any) -> bool:
    """Nothing of the test is under way in the gateway, and its sessions are gone: another test may have it."""
    loop = asyncio.get_running_loop()
    end = loop.time() + SETTLE_SECONDS
    quiet_since = loop.time()
    while loop.time() - quiet_since < QUIET_SECONDS:
        under_way = [name for name, is_so in (
            ("the model", model.busy), ("the host", live.state() != "RUNNING"), ("a turn or a job", _open(live.cfg)),
        ) if is_so]  # fmt: skip
        if loop.time() > end:
            log.info("the gateway is not kept: still under way: %s", ", ".join(under_way))
            return False
        if under_way:
            quiet_since = loop.time()
        await asyncio.sleep(0.1)
    runtime, layout = rt.Runtime(live.cfg.host.runtime_dir), reference.layout_of(live.cfg)
    if os.environ.get("KLEPA_TRIAL_NO_WIPE"):
        return True
    argv = [str(runtime.node), str(FORGET), str(runtime.openclaw_entry.parent)]
    env = rt.gateway_env(runtime, layout) | {"OPENCLAW_PROFILE": rt.PROFILE}
    result = await asyncio.to_thread(rt._run, argv, env=env, timeout=60)
    with contextlib.suppress(ValueError, IndexError):
        left = json.loads(result.stdout.strip().split("\n")[-1])
        for path in layout.state_dir.glob("agents/*/sessions/*.deleted.*"):  # as Core removes them (sessions.py)
            path.unlink(missing_ok=True)
        if result.returncode == 0 and all(key.endswith(":main") for key in left):
            log.info("the gateway is kept, %.1f s after the test", loop.time() - end + SETTLE_SECONDS)
            return True
    log.info("the gateway is not kept: its sessions stay: %s", (result.stdout or result.stderr)[-300:])
    return False


def _open(cfg: Any) -> bool:
    """A turn or a job that has not ended."""
    sql = "SELECT 1 FROM host_message WHERE answered_at IS NULL AND cancelled_at IS NULL AND missed_at IS NULL LIMIT 1"
    return bool(query(cfg, sql)) or bool(query(cfg, "SELECT 1 FROM job WHERE state IN ('queued', 'running') LIMIT 1"))
