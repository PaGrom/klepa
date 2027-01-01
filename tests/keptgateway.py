"""A gateway that one worker keeps running from one live test to the next (#478, docs/architecture.md: Testing).

Starting a gateway and passing the gate took about a minute of each live test, and most of the suite's CPU. A test
that asks for `kept=True` may get the gateway the last such test left. Everything else is its own: a Core started
afresh on an empty core.db, journal and documents folder, a new fake Telegram and a new model, on the ports the
gateway knows. Core takes the running gateway through its whole gate, as after its own restart, and restarts it by
itself when the config is another one.

What a test leaves in the gateway could reach the next one. Its chats are reset, as Core forgets one (sessions.py), and
all other sessions deleted; the members' notes go too, and are searched for until OpenClaw's index has lost them. A chat
is not deleted: with no reset time of a session OpenClaw's Telegram plugin puts the last messages it remembers into the
next turn, and a reset after a delete makes the chat the gateway owner's, whose tools change their names (#766). A
gateway is kept only after a test that passed, whose model never failed (OpenClaw then keeps away from the provider for
a while), that left nothing under way, and no chat of the gateway owner's. After any other it goes, and the next test
starts one.
What stays besides:
- gateway.log, and the last test's config until Core writes the next one's;
- the texts of forgotten conversations, in the agents' stores: a test reads its own there (`transcript`);
- what the plugin holds in memory: a tab's binding, members' names and usernames as their messages
  gave them, and for a while, under a chat and a text, a send approved but never made (10 minutes) and a message
  dispatched (an hour).
So a test that looks through a whole store, or asserts that no send was cancelled, looks for words of its own or starts
its own gateway.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import inspect
import json
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from xdist.scheduler import LoadScheduling

from helpers import free_gateway_port, query, wait_until
from klepa_core import app as core_app
from klepa_core.forgetting import ASKED
from klepa_core.host import forgetsearch, reference, sessions, workspaces
from klepa_core.host import runtime as rt
from klepa_core.host.gateway import NOT_LOADED

STAYS = {"host", "keys"}  # of the data folder: the gateway's own, and the key the plugin signs with
QUIET_SECONDS = 1.0  # nothing under way for this long: the plugin's last word to Core is through
SETTLE_SECONDS = 15.0
STARTS_AT_ONCE = 2
TURNS = Path(f"/tmp/klepa-test-starts-{os.getuid()}")  # one for this Mac, whatever TMPDIR a live run has
LIVE_FILES = ("test_gateway_live.py", "test_modules_live.py", "test_websearch_live.py")  # those on this stand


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


class NotUp(AssertionError):
    """The stand's gateway was too slow to come up, so the test proved nothing yet: it runs once more (conftest.py)."""


# where the time of the running test went, for the table at the end of a live run (conftest.py)
SPENT: dict[str, Any] = {}  # `kept`: it took a kept gateway; `left`: why it left none
PHASES = ("turn", "prepare", "start", "test", "end")


@contextlib.contextmanager
def spending(phase: str) -> Iterator[None]:
    begun = time.monotonic()
    try:
        yield
    finally:
        SPENT[phase] = SPENT.get(phase, 0.0) + time.monotonic() - begun


def split_start(cfg: Any, begun: float) -> None:
    """Core's first start is a part of the test's own time: `begun` is when it began, by the clock on the wall."""
    turns = (
        "SELECT r.reached_model_at - m.created_at AS s FROM host_run r JOIN host_message m ON m.id = r.host_message_id "
        "WHERE m.kind = 'text' AND r.reached_model_at IS NOT NULL AND r.run_id NOT LIKE 'replay-%'"
    )
    try:
        rows = query(cfg, "SELECT at FROM event_log WHERE kind = 'channel_opened' ORDER BY id LIMIT 1")
        SPENT["to the model"] = [float(row["s"]) for row in query(cfg, turns)]
    except sqlite3.Error:  # a test may leave anything there, and this is a table's number
        return
    if rows and "test" in SPENT:
        start = datetime.fromisoformat(rows[0]["at"]).timestamp() - begun
        SPENT["start"], SPENT["test"] = start, max(SPENT["test"] - start, 0.0)


def table(tests: list[tuple[str, float, dict[str, Any]]]) -> list[str]:
    """Each live test's seconds, the longest first, and what they add up to over all workers."""
    lines = [f"{'all':>6}" + "".join(f"{phase:>9}" for phase in PHASES)]
    totals = {phase: sum(spent.get(phase, 0.0) for _, _, spent in tests) for phase in PHASES}
    everything = ("of all workers", sum(seconds for _, seconds, _ in tests), totals)
    for name, seconds, spent in [everything, *sorted(tests, key=lambda test: -test[1])]:
        numbers = "".join(f"{spent.get(phase, 0.0):9.0f}" for phase in PHASES)
        whose = {True: "kept", False: "own", None: ""}[spent.get("kept")]
        name += "  (its first start)" if spent.get("again") else ""
        left = f"  (left none: {spent['left']})" if spent.get("left") else ""
        lines.append(f"{seconds:6.0f}{numbers}  {whose:4}  {name}{left}")
    waits = sorted(wait for _, _, spent in tests for wait in spent.get("to the model", ()))
    if waits:  # how a busy Mac shows in Klepa itself: from a person's text to the model's request
        half, tenth = waits[len(waits) // 2], waits[len(waits) * 9 // 10]
        lines.append(
            f"a text reached the model after {half:.1f} s, one in ten after {tenth:.1f} s ({len(waits)} texts)"
        )
    return lines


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


async def ports_of_its_own(*servers: Any) -> int:
    """A gateway that may be kept knows these servers' ports, and nobody holds them between two tests: they come from
    the worker's own ports, for the system would hand its own out again. Returns the port for Core's proxy."""
    first = free_gateway_port()
    for port, server in enumerate(servers, first + 1):
        await server.move(port)
    return first


async def move_in(kept: KeptGateway, install: dict[str, Path], fake_tg: Any, service_tg: Any, model: Any) -> None:
    """The next test moves in: the folders the gateway knows, emptied of the last test's, and its ports."""
    for name in ("data_dir", "documents_dir", "token_file", "service_token_file"):
        install[name] = kept.install[name]
    inbound = install["data_dir"] / "host" / "state" / "media" / "inbound"  # what OpenClaw saved of the last test's
    left = [*inbound.iterdir()] if inbound.is_dir() else []
    left += [path for path in (install["data_dir"] / "keys").iterdir() if path.is_dir()]  # the modules' passwords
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


def signed_in(monkeypatch: Any) -> None:
    """Core's first look for the model's sign-in on a kept gateway is answered here (#1248): a gate has seen it at the
    gateway's last start, no test that keeps its gateway takes it away, and the look is a process of OpenClaw's of 2 s.
    The model's probe comes right after it all the same. Every later look is the real one: of a Core that starts again,
    or starts its gateway again."""
    real, looked = rt.model_token_stored, []

    def stored(*args: Any, **options: Any) -> bool | None:
        if looked:
            return real(*args, **options)
        looked.append(True)
        return True

    monkeypatch.setattr(rt, "model_token_stored", stored)


def in_order(items: list[Any]) -> list[Any]:
    """The live tests that may take a kept gateway first, together: one that starts its own stops the kept one."""

    def takes_one(item: Any) -> bool:
        return item.path.name in LIVE_FILES and "kept=True" in inspect.getsource(item.function)

    return sorted(items, key=lambda item: not takes_one(item))


class FromBothEnds(LoadScheduling):
    """Every second worker takes its tests from the end, where those are that start their own gateway. With all workers
    there at once each start waited half a minute for its turn (#478). Each gets two tests at a time: a longer batch
    of slow ones could not go to a worker that has nothing left."""

    def __init__(self, config: Any, log: Any = None) -> None:
        super().__init__(config, log)
        self.maxschedchunk = 2

    def _send_tests(self, node: Any, num: int) -> None:
        if int(node.gateway.id.removeprefix("gw")) % 2:
            self.pending[:] = self.pending[-num:][::-1] + self.pending[:-num]
        super()._send_tests(node, num)


@contextlib.asynccontextmanager
async def turn_to_start(folder: Path = TURNS) -> AsyncIterator[Callable[[], None]]:
    """Held while a gateway starts: at most two at once, over all workers of all runs. A start is mostly work for the
    CPU, and with four at once each took up to 73 s, past Core's own limit for the first heartbeat (#359, 2026-12-22).
    Yields what ends the turn early; the end of the block does it too."""
    folder.mkdir(mode=0o700, exist_ok=True)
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


def tell(live: Any, model: Any) -> None:
    """What the model, Core and its gateway did, into the failed test's output, never in its failure's place."""
    with _telling():
        _tell(live, model)


@contextlib.contextmanager
def _telling() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        print("what the gateway did cannot be told:", repr(exc))


@contextlib.contextmanager
def telling_the_stop(cfg: Any, failed: bool) -> Iterator[None]:
    """Around the end of a stand: what the gateway says from there on, when the test failed or its end does. OpenClaw
    tells at its stop of a delivery recovery that hangs (#1018)."""
    log_path, began = None, 0
    with contextlib.suppress(Exception):  # no log yet: from its first line
        log_path = reference.layout_of(cfg).gateway_log
        began = log_path.stat().st_size
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        if failed:
            with _telling():
                assert log_path is not None
                said = log_path.read_bytes()[began:].decode("utf-8", "replace")
                print("the gateway's stop:")
                _print_log(said.splitlines()[-30:])


def _tell(live: Any, model: Any, lines: int = 60) -> None:
    for crash in model.crashes:
        print("the test's script for the model broke:", crash)
    for row in query(live.cfg, "SELECT at, kind, data FROM event_log ORDER BY id DESC LIMIT ?", lines)[::-1]:
        print(row["at"], row["kind"], row["data"][:200])
    layout = reference.layout_of(live.cfg)
    if layout.gateway_log.exists():
        _print_log(layout.gateway_log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    with closing(sqlite3.connect(f"file:{layout.state_dir / 'state' / 'openclaw.sqlite'}?mode=ro", uri=True)) as conn:
        for row in conn.execute(  # its times are milliseconds since 1970; never the text itself
            "SELECT id, status, recovery_state, retry_count, enqueued_at, last_attempt_at, updated_at "
            "FROM delivery_queue_entries ORDER BY enqueued_at DESC LIMIT 10"
        ):
            print("in OpenClaw's delivery queue:", *row)


def _print_log(lines: list[str]) -> None:
    for line in lines:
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
            SPENT["left"] = why
            return False
        if under_way:
            quiet_since = loop.time()
        await asyncio.sleep(0.1)
    return True


async def emptied(cfg: Any, model: Any) -> bool:
    """Once Core has stopped: nothing of the test is left in the gateway that a next one could meet."""
    layout = reference.layout_of(cfg)
    why = await asyncio.to_thread(_emptied, core_app._session_call(cfg), layout)
    if why is None and (model.busy or await asyncio.to_thread(_under_way, layout)):
        why = "something is under way"
    if why is not None:
        SPENT["left"] = why
    return why is None


def _emptied(call: sessions.Call, layout: reference.HostLayout) -> str | None:
    """None, or why the gateway cannot serve another test. The reason names no session, for it goes to the log."""
    try:
        rows = sessions.listed(call)
        chats = [row for row in rows if ":telegram:" in str(row.get("key"))]
        if any(sessions.gateway_made(row) for row in chats):
            return "a chat is the gateway owner's"
        for row in chats:
            if not sessions.reset(call, layout, str(row["key"])):
                return "a chat was not reset"
        others = {str(row["key"]) for row in rows if row not in chats and not str(row["key"]).endswith(":main")}
        for key in others:  # an agent's main session stays
            if not sessions.delete_one(call, layout, key, again=sessions.DELETE_AGAIN_SECONDS):
                return "a session was not deleted"
        left = set(sessions.listed_keys(call)) - {str(row["key"]) for row in chats}
        if not all(key.endswith(":main") for key in left):
            return "a session came back"
        return None if _notes_gone(call, layout) else "a note is still found"
    except (rt.HostRuntimeError, OSError) as exc:
        return f"the gateway did not answer: {type(exc).__name__}"


def _notes_gone(call: sessions.Call, layout: reference.HostLayout) -> bool:
    """The members' notes are deleted and out of OpenClaw's index: only a search gets it refreshed, and that one still
    answers from the old one (host/forgetsearch.py)."""
    for workspace in layout.host_dir.glob("workspace-m*"):
        notes = [path for path in (workspace / "MEMORY.md", *(workspace / "memory").glob("*.md")) if path.is_file()]
        texts = [path.read_text(encoding="utf-8", errors="replace").strip() for path in notes]
        lines = {text.split("\n")[-1] for text in texts if text}  # one of each: a file leaves the index as a whole
        for path in notes:
            path.unlink()
        # nothing here is a loss: neither to OpenClaw, nor to the next Core, which would tell the owner (#969)
        workspaces.make_notes_folder(workspace)
        workspaces._seen(workspace).unlink(missing_ok=True)
        until = time.monotonic() + SETTLE_SECONDS
        for line in lines:
            params = {"agentId": workspace.name.removeprefix("workspace-"), "query": line[:ASKED], "minScore": 0}
            while not (forgetsearch._fresh(found := call("memory.search", params, 10.0)) and not found["results"]):
                if time.monotonic() > until:
                    return False
                time.sleep(0.5)
    return True


def _open(cfg: Any) -> bool:
    """A turn or a job that has not ended."""
    message = "SELECT 1 FROM host_message WHERE answered_at IS NULL AND cancelled_at IS NULL AND missed_at IS NULL"
    sqls = (message, "SELECT 1 FROM job WHERE state IN ('queued', 'running')")
    try:
        with closing(sqlite3.connect(cfg.core_db_path)) as conn:
            return any(conn.execute(sql).fetchone() for sql in sqls)
    except sqlite3.Error:  # locked: not known, so not ended (`query` would call it empty)
        return True


def _under_way(layout: reference.HostLayout) -> bool:
    """An update OpenClaw read and has not dispatched to its end (Core reads an album's parts there, ingress.py), or a
    text it has yet to send."""
    path = layout.state_dir / "state" / "openclaw.sqlite"
    sqls = (
        "SELECT 1 FROM channel_ingress_events WHERE channel_id = 'telegram' AND status != 'completed'",
        "SELECT 1 FROM delivery_queue_entries WHERE status NOT IN ('completed', 'failed')",
    )
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            return any(conn.execute(sql).fetchone() for sql in sqls)
    except sqlite3.Error:  # not known, so not ended
        return True
