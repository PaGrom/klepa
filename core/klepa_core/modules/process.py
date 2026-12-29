"""One module's process for one person (#635): an MCP server that talks to Core over its stdin and stdout, in a sandbox
of its own, with a way out to its own hosts only.

Whatever it writes is outside text. What it answers goes back to the caller; nothing of it is ever in an exception, a
log or an alert. A process that breaks the protocol, is late or whose caller gave up is ended: its next answer could be
taken for another call's.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import __version__
from ..host.egress import EgressProxy
from ..processing.sandbox import MODULE_ENV, module_profile, start_module, stop_module
from .bundle import Bundle
from .forward import Forwarder

START_SECONDS = 5.0
CALL_SECONDS = 20.0
MAX_LINE = 1024 * 1024
PROTOCOL = "2025-06-18"
SAME_START_SECONDS = 3.0  # ps knows whole seconds, and Core notes the time just after the start
_FOOTPRINT = 2 + 7  # ri_phys_footprint in rusage_info_v0, in numbers of 8 bytes
BREATH_LINES = 100  # a module that writes without end must not hold Core's loop


# What the person linked, a password among it, comes to the process as the first line of its stdin and becomes its
# environment only there: what a program is started with can be read by every other program of the same user, for as
# long as it runs. Byte by byte, since the lines after it are the server's own.
_LINKED_FIRST = (
    "import json, os, runpy, sys\n"
    "line = bytearray()\n"
    "while not line.endswith(b'\\n'):\n"
    "    byte = os.read(0, 1)\n"
    "    if not byte: sys.exit(1)\n"
    "    line += byte\n"
    "os.environ.update(json.loads(line))\n"
    "del line, byte\n"
    "del sys.argv[0]\n"
    "runpy.run_path(os.path.abspath(sys.argv[0]), run_name='__main__')\n"
)


class ModuleFailed(Exception):
    """The process is gone. `kind`: start, timeout, died or protocol."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class Answer:
    text: str
    error: bool
    link_refused: bool = False  # the service no longer takes what the person linked
    items: tuple[str, ...] = ()  # what it says its text is of, for a later call to name
    file: Mapping[str, str] | None = None  # what it says of a file it wrote for Core (`files.py`)
    new: int | None = None  # asked what is new: how many there are, however many it shows
    newest: str | None = None  # and the id of the last of all it looked at
    newsletters: int | None = None  # and how many of the new ones are such
    things: tuple[Any, ...] = ()  # each thing it returned, with its sender, as it says (`several.things_of`)


class ModuleProcess:
    def __init__(
        self,
        bundle: Bundle,
        data_dir: Path,
        *,
        python: Path,
        running: Path,
        proxy: Callable[[], EgressProxy] | None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.bundle = bundle
        self.data_dir = data_dir
        self.python = python
        self.running = running
        self.env = dict(env or {})  # what its person linked
        self._new_proxy = proxy
        self._proxy: EgressProxy | None = None
        self._forwarders: list[Forwarder] = []
        self._process: asyncio.subprocess.Process | None = None
        self._note: Path | None = None
        self._last_id = 0

    @property
    def pid(self) -> int:
        return 0 if self._process is None else self._process.pid

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def start(self) -> list[dict[str, Any]]:
        """Starts it and gives the tools it lists."""
        try:
            async with asyncio.timeout(START_SECONDS):
                await self._launch()
                hello = {"protocolVersion": PROTOCOL, "capabilities": {}}
                await self._request("initialize", {**hello, "clientInfo": {"name": "klepa", "version": __version__}})
                await self._send({"method": "notifications/initialized"})
                result = (await self._request("tools/list", {})).get("result")
                tools = result.get("tools") if isinstance(result, dict) else None
                if not isinstance(tools, list):
                    raise ModuleFailed("protocol")
                return tools
        except (ModuleFailed, OSError, ValueError):  # TimeoutError is an OSError
            await asyncio.shield(self.stop())
            raise ModuleFailed("start") from None
        except BaseException:
            await asyncio.shield(self.stop())
            raise

    async def call(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        seconds: float | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> Answer:
        """One call at a time: the hub sees to that. `meta`: what Core tells the module beside the arguments."""
        params = {"name": tool, "arguments": args} | ({"_meta": {"klepa": dict(meta)}} if meta else {})
        try:
            async with asyncio.timeout(CALL_SECONDS if seconds is None else seconds):
                message = await self._request("tools/call", params)
        except TimeoutError:
            await asyncio.shield(self.stop())
            raise ModuleFailed("timeout") from None
        except BaseException:  # broken, or its caller gave up
            await asyncio.shield(self.stop())
            raise
        if "error" in message:
            error = message["error"]
            text = error.get("message") if isinstance(error, dict) else None
            return Answer(text if isinstance(text, str) else "", error=True)
        content = message["result"].get("content")
        parts = [_text(part) for part in content] if isinstance(content, list) else []
        text = "\n".join(part for part in parts if part is not None)
        more = message["result"].get("structuredContent")
        more = more if isinstance(more, dict) else {}
        items, file, things = more.get("items"), more.get("file"), more.get("things")
        return Answer(
            text,
            error=message["result"].get("isError") is True,
            link_refused=more.get("link") == "refused",
            items=tuple(one for one in items if isinstance(one, str)) if isinstance(items, list) else (),
            file={key: one for key, one in file.items() if isinstance(one, str)} if isinstance(file, dict) else None,
            new=_whole_number(more.get("new")),
            newest=more["newest"] if isinstance(more.get("newest"), str) else None,
            newsletters=_whole_number(more.get("newsletters")),
            things=tuple(things) if isinstance(things, list) else (),
        )

    async def stop(self) -> None:
        """The process first, then its way out."""
        process, self._process = self._process, None
        if process is not None:
            await stop_module(process)
        forwarders, self._forwarders = self._forwarders, []
        for forwarder in forwarders:
            await forwarder.stop()
        proxy, self._proxy = self._proxy, None
        if proxy is not None:
            await proxy.stop()
        note, self._note = self._note, None
        if note is not None:
            note.unlink(missing_ok=True)

    async def _launch(self) -> None:
        root, data = Path(os.path.realpath(self.bundle.root)), self._folders()
        ports, way_out = [], {}
        if self._new_proxy is not None:
            self._proxy = self._new_proxy()
            await self._proxy.start()
            ports = [self._proxy.port]
            way_out = dict.fromkeys(("HTTPS_PROXY", "HTTP_PROXY"), f"http://127.0.0.1:{self._proxy.port}")
            forward = {}
            for host, port in self.bundle.hosts:
                if port != 443:
                    self._forwarders.append(Forwarder(self._proxy, host, port))
                    forward[f"{host}:{port}"] = await self._forwarders[-1].start()
            ports += forward.values()
            way_out["KLEPA_FORWARD"] = json.dumps(forward)

        def expand(text: str) -> str:
            # in one pass: what a placeholder became is not looked at again
            head, *rest = text.split("${PLUGIN_ROOT}")
            return str(root).join(part.replace("${PLUGIN_DATA}", str(data)) for part in (head, *rest))

        env = {name: expand(value) for name, value in self.bundle.env.items() if name not in self.env}
        env |= {
            "PATH": "/usr/bin:/bin",
            "HOME": str(data),
            "TMPDIR": str(data / "tmp"),
            "LANG": "en_US.UTF-8",
            "PLUGIN_ROOT": str(root),
            "PLUGIN_DATA": str(data),
            **way_out,
        }
        linked = {name: value for name, value in self.env.items() if name not in env}
        if refused := sorted(name for name in linked if not MODULE_ENV.fullmatch(name)):
            raise ValueError(f"a module may not have the variables {', '.join(refused)}")
        python = Path(os.path.realpath(self.python))
        first = ["-c", _LINKED_FIRST] if linked else []
        self._process = await start_module(
            [str(python), "-I", "-B", *first, *(expand(arg) for arg in self.bundle.args)],
            module_profile(python, root, data, ports),
            cwd=Path(expand(self.bundle.cwd)),
            env=env,
            limit=MAX_LINE,
        )
        self._note = self.running / str(self._process.pid)
        self._note.write_text(str(time.time()))
        if linked:
            await self._write(json.dumps(linked))  # ASCII, and no line end in it

    def _folders(self) -> Path:
        """Its own folder, with what it needs in there. A link the module left there is taken away, not followed."""
        self.data_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = Path(os.path.realpath(self.data_dir.parent)) / self.data_dir.name
        _own_folder(data)
        _own_folder(data / "tmp")
        base, *parts = self.bundle.cwd.split("/")
        if base == "${PLUGIN_DATA}":
            folder = data
            for part in parts:
                folder = folder / part
                _own_folder(folder)
        return data

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Sends one request and reads up to its answer; what comes before that is not for Core."""
        self._last_id += 1
        await self._send({"id": self._last_id, "method": method, "params": params})
        lines = 0
        while True:
            lines += 1
            if lines % BREATH_LINES == 0:
                await asyncio.sleep(0)
            message = _message(await self._line())
            if message is None:
                continue
            if "method" in message:
                if "id" in message:  # it asks Core for something: Core offers nothing
                    error = {"code": -32601, "message": "Method not found"}
                    await self._send({"id": message["id"], "error": error})
                continue
            if message.get("id") != self._last_id or isinstance(message["id"], bool):
                continue
            if "error" not in message and not isinstance(message.get("result"), dict):
                raise ModuleFailed("protocol")
            return message

    async def _send(self, message: dict[str, Any]) -> None:
        await self._write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False))

    async def _write(self, line: str) -> None:
        if self._process is None or self._process.stdin is None:
            raise ModuleFailed("died")
        try:
            self._process.stdin.write(line.encode("utf-8", "replace") + b"\n")
            await self._process.stdin.drain()
        except ConnectionError:
            raise ModuleFailed("died") from None

    async def _line(self) -> bytes:
        if self._process is None or self._process.stdout is None:
            raise ModuleFailed("died")
        try:
            return await self._process.stdout.readuntil(b"\n")
        except asyncio.IncompleteReadError:
            raise ModuleFailed("died") from None
        except asyncio.LimitOverrunError:
            raise ModuleFailed("protocol") from None


def _message(line: bytes) -> dict[str, Any] | None:
    try:
        text = line.decode("utf-8")  # json would take UTF-16 and UTF-32 too
        message = json.loads(text)
        if "\\ud" in text.lower():
            message = whole(message)
    except (ValueError, RecursionError):  # a library's greeting on stdout, say
        return None
    return message if isinstance(message, dict) else None


def whole(value: Any) -> Any:
    """What JSON gave, with a ? for each half of a surrogate pair: it would fail wherever Core writes it."""
    return json.loads(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))


def _text(part: object) -> str | None:
    text = part.get("text") if isinstance(part, dict) and part.get("type") == "text" else None
    return text if isinstance(text, str) else None


def _whole_number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _own_folder(folder: Path) -> None:
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            folder.unlink()
            folder.mkdir(mode=0o700)


def memory_of(pids: Sequence[int]) -> dict[int, int]:
    """The bytes of memory each process holds, of those that are there: macOS's footprint, which counts what it has
    compressed or swapped out too. ps would not, and a module could hold much and seem small."""
    if sys.platform != "darwin":  # no module runs elsewhere
        return {}
    ask = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage
    held = {}
    for pid in pids:
        usage = (ctypes.c_uint64 * 12)()  # rusage_info_v0: an id of 16 bytes, then ten numbers
        if ask(ctypes.c_int(pid), ctypes.c_int(0), ctypes.byref(usage)) == 0:
            held[pid] = int(usage[_FOOTPRINT])
    return held


def _started_at(pid: int) -> float:
    """When a process started, as ps says it, to the second; 0 if there is none."""
    ps = ["/bin/ps", "-o", "lstart=", "-p", str(pid)]
    try:
        answer = subprocess.run(ps, env={"LC_ALL": "C", "TZ": "UTC"}, capture_output=True, text=True, timeout=5)
        return datetime.strptime(answer.stdout.strip() + " +0000", "%a %b %d %H:%M:%S %Y %z").timestamp()
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def end_leftovers(running: Path) -> int:
    """At Core's start: ends the modules a killed Core left running. A number that another program has got since then is
    left alone: its start time is another."""
    ended = 0
    for note in running.iterdir() if running.is_dir() else ():
        with contextlib.suppress(OSError, ValueError):
            pid = int(note.name) if note.name.isdecimal() else 0
            if pid > 1 and abs(_started_at(pid) - float(note.read_text())) < SAME_START_SECONDS:
                os.killpg(pid, signal.SIGKILL)
                ended += 1
        note.unlink(missing_ok=True)
    return ended
