"""The sandbox a module's process lives in (#635): it is told what it may do, everything else is refused."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from klepa_core.processing.sandbox import end_group, module_profile, sandbox_available, start_module, stop_module

pytestmark = pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")

REFUSED = ["refused", "PermissionError"]  # by the sandbox, not by a missing file or a closed port
PYTHON = Path(os.path.realpath(sys._base_executable))
FETCH = """
import ctypes, sys
objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p
def send(target, name, *args):
    call = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, *[type(a) for a in args])
    return call(("objc_msgSend", objc))(target, objc.sel_registerName(name), *args)
def fetch(url):
    text = send(objc.objc_getClass(b"NSString"), b"stringWithUTF8String:", ctypes.c_char_p(url.encode()))
    link = send(objc.objc_getClass(b"NSURL"), b"URLWithString:", ctypes.c_void_p(text))
    return send(objc.objc_getClass(b"NSData"), b"dataWithContentsOfURL:", ctypes.c_void_p(link))
"""
PROBE = (
    FETCH
    + """
import fcntl, json, os, socket, ssl, struct, subprocess, zoneinfo
def connect(host, port):
    socket.create_connection((host, port), 3).close()
def listen():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); s.listen()
def fork():
    if os.fork() == 0:
        os._exit(0)
def write(path):
    with open(path, "w") as f: f.write("x")
libc = ctypes.CDLL(None, use_errno=True)
def refused():
    raise PermissionError if ctypes.get_errno() == 1 else OSError(ctypes.get_errno(), "")
def sysctl(*name):
    size, out = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)
    if libc.sysctl((ctypes.c_int * len(name))(*name), len(name), out, ctypes.byref(size), None, 0):
        refused()
    return out.raw[:size.value].decode("latin-1")
def info(pid, flavor):
    out = ctypes.create_string_buffer(1 << 16)
    if libc.proc_pidinfo(pid, flavor, ctypes.c_uint64(0), out, len(out)) <= 0:
        refused()
    return out.raw.strip(b"\\0").decode("latin-1")
def datagram(port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(b"x", ("127.0.0.1", port))
def reserve(path, size):
    with open(path, "wb") as f:  # 42: F_PREALLOCATE, which fcntl does not name
        os.unlink(path)
        fcntl.fcntl(f, 42, struct.pack("=IiqqQ", 4, 3, 0, size, 0))
def works():
    ssl.create_default_context(); zoneinfo.ZoneInfo("Europe/Berlin"); os.urandom(8)
do = {
    "connect": connect, "listen": listen, "fork": fork, "write": write, "works": works,
    "reserve": reserve,
    "arguments": lambda pid: sysctl(1, 49, pid), "processes": lambda: len(sysctl(1, 14, 0)), "info": info,
    "datagram": datagram, "resolve": lambda name: socket.getaddrinfo(name, 443),
    "read": lambda path: open(path).read(), "list": os.listdir,
    "run": lambda path: subprocess.run([path], check=False),
    "link": os.link, "rename": os.rename, "rmdir": os.rmdir, "symlink": os.symlink,
    "env": lambda: sorted(os.environ), "fetch": lambda url: bool(fetch(url)), "cwd": os.getcwd,
}
for line in sys.stdin:
    name, *args = json.loads(line)
    try:
        answer = ["ok", do[name](*args)]
    except Exception as error:
        answer = ["refused", type(error).__name__]
    print(json.dumps(answer, default=str), flush=True)
"""
)


class Module:
    def __init__(self, tmp_path):
        self.bundle, self.data = tmp_path / "core" / "bundle", tmp_path / "core" / "demo" / "1"
        self.other = tmp_path / "core" / "demo" / "2"
        for folder in (self.bundle, self.data, self.other):
            folder.mkdir(parents=True)
        (self.bundle / "server.py").write_text(PROBE)
        (self.other / "secret").write_text("x")
        (tmp_path / "core" / "core.db").write_text("x")
        self.core = tmp_path / "core"
        self.process = None

    async def ask(self, *what):
        self.process.stdin.write(json.dumps(what).encode() + b"\n")
        return json.loads(await asyncio.wait_for(self.process.stdout.readline(), 20))


@asynccontextmanager
async def running(tmp_path, ports=(), env=None, code=None):
    module = Module(tmp_path)
    if code is not None:
        (module.bundle / "server.py").write_text(code)
    module.process = await start_module(
        [str(PYTHON), "-I", "-B", str(module.bundle / "server.py")],
        module_profile(PYTHON, module.bundle, module.data, ports),
        cwd=module.bundle,
        env=env or {},
    )
    try:
        yield module
    finally:
        await stop_module(module.process)


@pytest.fixture
def listener():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(1)
        yield server


@pytest.fixture
def other_listener():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(1)
        yield server


def port(server):
    return server.getsockname()[1]


async def test_a_module_reaches_its_port_and_nothing_else(tmp_path, listener, other_listener):
    async with running(tmp_path, [port(listener)]) as module:
        assert await module.ask("works") == ["ok", None]
        assert (await module.ask("connect", "127.0.0.1", port(listener)))[0] == "ok"
        for what in (
            ("connect", "127.0.0.1", port(other_listener)),
            ("connect", "1.1.1.1", 443),
            ("listen",),
        ):
            assert await module.ask(*what) == REFUSED, what
        assert await module.ask("resolve", "example.org") == ["refused", "gaierror"]


async def test_its_port_is_one_protocol_of_one_address(tmp_path, listener):
    with socket.socket(socket.AF_INET6) as six:
        six.bind(("::1", port(listener)))
        six.listen()
        async with running(tmp_path, [port(listener)]) as module:
            assert await module.ask("connect", "::1", port(listener)) == REFUSED
            assert await module.ask("datagram", port(listener)) == REFUSED


async def test_a_module_sees_nothing_of_other_processes(tmp_path):
    """Neither what they were started with, which may hold a key, nor where they are and what they hold open."""
    other = subprocess.Popen(["/bin/sleep", "60"], env={"KEY": "SECRETMAIL77"})
    try:
        async with running(tmp_path) as module:
            assert await module.ask("arguments", other.pid) == REFUSED
            assert await module.ask("processes") == REFUSED
            for flavor in (1, 3, 9):  # its open files, its own data, its folder
                assert await module.ask("info", other.pid, flavor) == REFUSED, flavor
            assert await module.ask("works") == ["ok", None]
    finally:
        other.kill()
        other.wait()


async def test_with_no_port_it_reaches_nothing(tmp_path, listener):
    async with running(tmp_path) as module:
        assert await module.ask("connect", "127.0.0.1", port(listener)) == REFUSED


async def test_a_module_reads_its_bundle_and_writes_only_its_folder(tmp_path):
    async with running(tmp_path) as module:
        assert (await module.ask("read", str(module.bundle / "server.py")))[0] == "ok"
        assert await module.ask("cwd") == ["ok", os.path.realpath(module.bundle)]
        assert (await module.ask("write", str(module.data / "mine")))[0] == "ok"
        assert await module.ask("read", str(module.data / "mine")) == ["ok", "x"]
        for what in (
            ("write", str(module.bundle / "server.py")),
            ("write", str(module.other / "secret")),
            ("write", "/private/tmp/klepa-module-test"),
            ("list", str(Path.home())),
            ("list", "/Users"),
            ("list", "/Applications"),
            ("list", "/Library/Application Support"),
            ("list", "/private/tmp"),
            ("list", str(module.core)),
            ("read", "/etc/passwd"),
            ("read", str(module.core / "core.db")),
            ("read", str(module.other / "secret")),
        ):
            assert await module.ask(*what) == REFUSED, what


async def test_a_module_brings_nothing_into_its_folder_from_outside(tmp_path):
    """Its folder is readable to it whatever is in there, and Core opens it again at the next start."""
    async with running(tmp_path) as module:
        for what in (
            ("link", str(module.core / "core.db"), str(module.data / "db")),
            ("rename", str(module.core / "core.db"), str(module.data / "db")),
            ("rmdir", str(module.data)),
            ("rename", str(module.data), str(module.data / "x")),
        ):
            assert await module.ask(*what) == REFUSED, what
        assert (await module.ask("symlink", str(module.other), str(module.data / "other")))[0] == "ok"
        assert await module.ask("read", str(module.data / "other" / "secret")) == REFUSED


def test_a_folder_that_became_a_link_is_no_folder_of_a_module(tmp_path):
    (tmp_path / "bundle").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "1").symlink_to(tmp_path / "other")

    with pytest.raises(ValueError, match="link"):
        module_profile(PYTHON, tmp_path / "bundle", tmp_path / "1", [])


async def test_a_module_reserves_no_room(tmp_path):
    """Room set aside for a file is held to no limit of a file's size, and in a deleted file nobody sees it."""
    async with running(tmp_path) as module:
        assert await module.ask("reserve", str(module.data / "gone"), 1 << 20) == REFUSED


@pytest.mark.parametrize("name", ["DYLD_INSERT_LIBRARIES", "MallocLogFile", "__XPC_DYLD_INSERT_LIBRARIES"])
async def test_its_environment_does_not_touch_what_starts_it(tmp_path, name):
    """sandbox-exec has it before the sandbox stands: a library named here would be loaded outside it on a Mac without
    System Integrity Protection, as CI's are, and a log written."""
    with pytest.raises(ValueError, match=name):
        async with running(tmp_path, env={name: "/nowhere", "MODE": "a"}):
            pass


async def test_a_module_starts_no_process(tmp_path):
    async with running(tmp_path) as module:
        for what in (("run", "/bin/ls"), ("run", "/usr/bin/osascript"), ("run", str(PYTHON)), ("fork",)):
            assert await module.ask(*what) == REFUSED, what


def heard(server):
    try:
        server.accept()[0].close()
    except TimeoutError:
        return False
    return True


async def test_a_module_cannot_ask_a_system_service_to_fetch(tmp_path, other_listener):
    url = f"http://127.0.0.1:{port(other_listener)}/"
    outside = subprocess.Popen([str(PYTHON), "-I", "-c", f"{FETCH}\nfetch({url!r})"])
    try:
        assert await asyncio.to_thread(heard, other_listener)  # it does fetch where nothing forbids it
    finally:
        outside.kill()
        outside.wait()
    while heard(other_listener):
        pass

    async with running(tmp_path) as module:
        assert await module.ask("fetch", url) == ["ok", False]
        assert not await asyncio.to_thread(heard, other_listener)


async def test_it_gets_none_of_cores_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEPA_X", "1")

    async with running(tmp_path, env={"LANG": "en_US.UTF-8", "MODE": "a"}) as module:
        _, names = await module.ask("env")

    assert [name for name in names if not name.startswith("__CF")] == ["LANG", "MODE"]


async def test_stop_ends_it(tmp_path):
    code = textwrap.dedent("""
        import signal, sys, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("up", flush=True)
        while True: time.sleep(1)
    """)
    async with running(tmp_path, code=code) as module:
        assert await asyncio.wait_for(module.process.stdout.readline(), 20) == b"up\n"
        await asyncio.wait_for(stop_module(module.process), 5)
        assert module.process.returncode == -signal.SIGKILL
        await stop_module(module.process)  # once more does no harm


async def test_one_that_ended_by_itself_is_not_signalled(tmp_path, monkeypatch):
    """Its number may belong to another program by now."""
    async with running(tmp_path, code="") as module:
        assert await asyncio.wait_for(module.process.wait(), 20) == 0
        signalled = []
        monkeypatch.setattr(os, "killpg", lambda *what: signalled.append(what))
        await stop_module(module.process)
        assert signalled == []


async def test_stop_ends_one_that_floods(tmp_path):
    code = "import sys\nwhile True: sys.stdout.write('x' * 65536)"
    async with running(tmp_path, code=code) as module:
        await asyncio.sleep(1)  # nobody reads: its pipe and Core's buffer are full
        await asyncio.wait_for(stop_module(module.process), 5)


def test_a_quote_in_a_path_stays_inside_it(tmp_path):
    folder = tmp_path / 'a" (subpath "/'
    folder.mkdir()

    assert r"/a\" (subpath \"" in module_profile(PYTHON, folder, tmp_path, [])


def test_a_program_that_has_just_ended_by_itself_is_stopped_without_an_error():
    """macOS refuses a signal to a process that ended and that nobody has asked about yet."""
    with subprocess.Popen(["/usr/bin/true"], start_new_session=True) as process:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        end_group(process.pid)
    end_group(process.pid)  # and when it was asked about
