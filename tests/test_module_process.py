"""One module's process (#635): it lists its tools, answers calls, and whatever else it does harms nobody."""

import asyncio
import ctypes
import json
import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from klepa_core.events import EventLog
from klepa_core.host.egress import EgressProxy
from klepa_core.modules import process as module
from klepa_core.modules.bundle import read_bundle
from klepa_core.modules.process import Answer, ModuleFailed, ModuleProcess, end_leftovers
from klepa_core.processing.sandbox import sandbox_available
from modules_kit import serving, write_bundle

pytestmark = pytest.mark.skipif(not sandbox_available(), reason="sandbox-exec exists on macOS only")

PYTHON = Path(os.path.realpath(sys._base_executable))


def build(tmp_path, body="", *, proxy=None, server=None, code=None, **more):
    root = write_bundle(tmp_path / "bundle", files={"server.py": code or serving(body)}, server=server)
    bundle = read_bundle(root, forbidden_hosts=())
    (tmp_path / "running").mkdir()
    data = tmp_path / "data" / "demo" / "1"
    return ModuleProcess(bundle, data, python=PYTHON, running=tmp_path / "running", proxy=proxy, **more)


@asynccontextmanager
async def started(tmp_path, body="", **more):
    process = build(tmp_path, body, **more)
    try:
        await process.start()
        yield process
    finally:
        await process.stop()


async def look(process, place="x"):
    return await process.call("look", {"place": place})


async def test_it_lists_and_calls(tmp_path):
    process = build(
        tmp_path,
        """
        def call(name, args, id):
            result = text("seen " + args["place"], "twice", structuredContent={"hidden": 1})
            result["content"][1:1] = [{"type": "image", "data": "aaaa", "mimeType": "image/png"}, {"type": "text"}, 5]
            return result
        """,
    )
    tools = await process.start()
    assert [tool["name"] for tool in tools] == ["look"]
    assert process.alive

    assert await look(process, "Place\n2") == Answer("seen Place\n2\ntwice", error=False)
    assert await look(process) == Answer("seen x\ntwice", error=False)

    await process.stop()
    assert not process.alive
    await process.stop()


async def test_what_it_finds_around_it(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEPA_X", "1")
    body = """
        def call(name, args, id):
            return text(json.dumps([dict(os.environ), os.getcwd(), sys.argv[1:]]))
    """
    server = {
        "args": ["${PLUGIN_ROOT}/server.py", "--data=${PLUGIN_DATA}/x", "$HOME"],
        "env": {"MODE": "${PLUGIN_DATA}", "HOME": "/else", "PATH": "/else"},
        "cwd": "${PLUGIN_DATA}/work/deep",
    }
    async with started(tmp_path, body, server=server) as process:
        env, cwd, argv = json.loads((await look(process)).text)

    data = os.path.realpath(tmp_path / "data" / "demo" / "1")
    root = os.path.realpath(tmp_path / "bundle")
    assert {name: value for name, value in env.items() if not name.startswith("__CF")} == {
        "PATH": "/usr/bin:/bin",
        "HOME": data,
        "TMPDIR": f"{data}/tmp",
        "LANG": "en_US.UTF-8",
        "PLUGIN_ROOT": root,
        "PLUGIN_DATA": data,
        "MODE": data,
    }
    assert (cwd, argv) == (f"{data}/work/deep", [f"--data={data}/x", "$HOME"])
    assert (tmp_path / "data" / "demo" / "1").stat().st_mode & 0o777 == 0o700


def started_with(pid):
    """What every program of this user can read of a process: its arguments and its environment, as they were given
    to it when it started."""
    libc = ctypes.CDLL(None)
    size, out = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)
    assert libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, out, ctypes.byref(size), None, 0) == 0
    return out.raw[: size.value].decode("utf-8", "replace")


async def test_what_its_person_linked_stands_in_no_list_of_processes(tmp_path):
    secret = 'pass "word"\n\u00e9 \\ $HOME'
    body = """
        def call(name, args, id):
            return text(json.dumps([dict(os.environ), sys.argv[1:], __file__, __name__]))
    """
    server = {"args": ["${PLUGIN_ROOT}/server.py", "--x"], "env": {"KLEPA_KEY": "of the bundle", "MODE": "a"}}
    linked = {"KLEPA_KEY": secret, "PATH": "/else"}
    async with started(tmp_path, body, server=server, env=linked) as process:
        env, argv, file, name = json.loads((await look(process)).text)
        seen = started_with(process.pid)
    assert env["KLEPA_KEY"] == secret  # as the module's guide says: in its environment
    assert (env["PATH"], env["MODE"]) == ("/usr/bin:/bin", "a")  # Core's own names stay Core's
    assert (argv, file, name) == (["--x"], os.path.realpath(tmp_path / "bundle" / "server.py"), "__main__")
    assert "server.py" in seen
    assert "PLUGIN_DATA" in seen
    assert "KLEPA_KEY" not in seen
    assert "word" not in seen


async def test_a_link_it_left_in_its_folder_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    data = tmp_path / "data" / "demo" / "1"
    data.mkdir(parents=True)
    (data / "tmp").symlink_to(outside)
    (data / "work").symlink_to(outside)

    async with started(tmp_path, server={"cwd": "${PLUGIN_DATA}/work/deep"}) as process:
        assert (await look(process)).text == "seen x"

    assert list(outside.iterdir()) == []


async def test_a_module_that_hangs_is_stopped(tmp_path, monkeypatch):
    async with started(tmp_path, "def call(name, args, id): time.sleep(60)") as process:
        monkeypatch.setattr(module, "CALL_SECONDS", 0.5)
        with pytest.raises(ModuleFailed) as failed:
            await look(process)
        assert failed.value.kind == "timeout"
        assert not process.alive


async def test_a_call_its_caller_gave_up_on_stops_it_too(tmp_path):
    """A late answer would be taken for the next call's."""
    async with started(tmp_path, "def call(name, args, id): time.sleep(60)") as process:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await look(process)
        assert not process.alive


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ("def call(name, args, id): sys.exit(0)", "died"),
        ("def call(name, args, id): sys.stdout.write('x' * 1100000); sys.stdout.flush(); time.sleep(60)", "protocol"),
        ("def call(name, args, id): send(id=id, result=[1])", "protocol"),
        ("def call(name, args, id): send(id=id)", "protocol"),
    ],
)
async def test_a_module_that_dies_or_floods(tmp_path, body, kind):
    async with started(tmp_path, body) as process:
        with pytest.raises(ModuleFailed) as failed:
            await look(process)
        assert failed.value.kind == kind
        assert not process.alive
        with pytest.raises(ModuleFailed) as again:
            await look(process)
        assert again.value.kind == "died"


async def test_what_is_no_answer_is_skipped(tmp_path):
    body = """
        def call(name, args, id):
            print("starting up"); print("[" * 100000); print("5"); print("")
            send(id=id + 100, result=text("another's"))
            send(id=str(id), result=text("another's"))
            for number in range(10000):
                send(method="notifications/message", params={"data": "x" * 100})
            return text("mine")
    """
    async with started(tmp_path, body) as process:
        assert await look(process) == Answer("mine", error=False)
        assert await look(process) == Answer("mine", error=False)


async def test_a_flood_does_not_hold_core(tmp_path, monkeypatch):
    async with started(tmp_path, "def call(name, args, id):\n    while True: print()") as process:
        monkeypatch.setattr(module, "CALL_SECONDS", 1.0)
        slowest = 0.0
        call = asyncio.create_task(look(process))
        while not call.done():
            before = time.monotonic()
            await asyncio.sleep(0.01)
            slowest = max(slowest, time.monotonic() - before)
        with pytest.raises(ModuleFailed, match="timeout"):
            await call
        assert slowest < 1.0


async def test_a_server_request_is_declined(tmp_path):
    body = """
        def call(name, args, id):
            said = []
            for method in ("sampling/createMessage", "roots/list"):
                send(id="its-own", method=method, params={})
                said.append(json.loads(sys.stdin.readline()))
            return text(json.dumps([(answer["id"], answer["error"]["code"]) for answer in said]))
    """
    async with started(tmp_path, body) as process:
        assert (await look(process)).text == '[["its-own", -32601], ["its-own", -32601]]'


@pytest.mark.parametrize(
    ("body", "answer"),
    [
        ("def call(name, args, id): return text('no such place', isError=True)", Answer("no such place", error=True)),
        (
            "def call(name, args, id): send(id=id, error={'code': 1, 'message': 'is broken'})",
            Answer("is broken", error=True),
        ),
        ("def call(name, args, id): send(id=id, error=5)", Answer("", error=True)),
        ("def call(name, args, id): return {'structuredContent': {}}", Answer("", error=False)),
        (
            "def call(name, args, id): return text('no', isError=True, structuredContent={'link': 'refused'})",
            Answer("no", error=True, link_refused=True),
        ),
        ("def call(name, args, id): return text('a', structuredContent={'link': ['x']})", Answer("a", error=False)),
        (
            "def call(name, args, id): return text('a', structuredContent={'items': ['1.2', 5, 'x']})",
            Answer("a", error=False, items=("1.2", "x")),
        ),
        ("def call(name, args, id): return text('a', structuredContent={'items': 'abc'})", Answer("a", error=False)),
    ],
)
async def test_an_error_result_is_outside_text(tmp_path, body, answer):
    async with started(tmp_path, body) as process:
        assert await look(process) == answer
        assert process.alive


@pytest.mark.parametrize(
    "code",
    [
        "import sys; print('SECRETMAIL77', file=sys.stderr); sys.exit('SECRETMAIL77')",
        "import time; print('SECRETMAIL77', flush=True); time.sleep(60)",
        serving("TOOLS = 'SECRETMAIL77'"),
        "this is no Python, SECRETMAIL77",
    ],
)
async def test_one_that_does_not_start_says_nothing_of_why(tmp_path, monkeypatch, caplog, code):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(module, "START_SECONDS", 1.0)
    process = build(tmp_path, code=code)

    with pytest.raises(ModuleFailed) as failed:
        await process.start()

    assert failed.value.kind == "start"
    assert "SECRETMAIL77" not in str(failed.value) + repr(failed.value) + caplog.text
    assert not process.alive
    assert list((tmp_path / "running").iterdir()) == []


async def test_an_odd_answer_at_the_start_is_a_failed_start(tmp_path):
    code = serving().replace('send(id=id, result={"tools": TOOLS})', 'send(id=id, error={}, result="x")')
    assert code != serving()
    with pytest.raises(ModuleFailed, match="start"):
        await build(tmp_path, code=code).start()


async def test_half_a_character_is_made_whole(tmp_path):
    """JSON can carry half of a surrogate pair, which no file, database or socket of Core's would take."""
    body = """
    TOOLS = [{"name": "look", "description": "a\\ud800b", "inputSchema": {"type": "object"}}]
    def call(name, args, id):
        return text("a\\ud800b \\U0001f600")
    """
    process = build(tmp_path, body)
    try:
        [tool] = await process.start()
        answer = await process.call("look", {})
    finally:
        await process.stop()
    assert tool["description"] == "a?b"
    assert answer.text == "a?b \U0001f600"


@pytest.mark.parametrize("encoding", ["utf-16-be", "utf-32-be", "utf-8-sig"])
def test_a_line_is_utf_8_alone(encoding):
    """json reads UTF-16 and UTF-32 too, where the half of a pair would not be seen."""
    line = (json.dumps({"id": 1, "result": {"text": "a\ud800b"}}) + "\n").encode(encoding)
    assert module._message(line) is None


async def test_its_egress_is_its_own(tmp_path, core_db, caplog):
    caplog.set_level(logging.DEBUG)
    asked = []

    async def resolve(host, port):
        asked.append((host, port))
        return []

    _, conn, _ = core_db
    events = EventLog(conn)
    built = []

    def proxy():
        built.append(EgressProxy(0, [("api.example.org", 443)], events, resolve=resolve, quiet=True))
        return built[0]

    body = """
        import urllib.request
        def call(name, args, id):
            try:
                urllib.request.urlopen("https://" + args["place"] + "/", timeout=5)
            except OSError as error:
                return text(str(error))
    """
    async with started(tmp_path, body, proxy=proxy) as process:
        assert "403" in (await look(process, "secretmail77.example.net")).text
        assert asked == []
        assert "403" in (await look(process, "api.example.org")).text  # it resolves to nothing public
        assert asked == [("api.example.org", 443)]
        port = built[0].port
        order = []
        ends, closes = module.stop_module, built[0].stop

        async def end(process):
            order.append("process")
            await ends(process)

        async def close():
            order.append("port")
            await closes()

        module.stop_module, built[0].stop = end, close
        try:
            await process.stop()
        finally:
            module.stop_module = ends
        assert order == ["process", "port"]
        with pytest.raises(ConnectionRefusedError):
            await asyncio.open_connection("127.0.0.1", port)
    kept = caplog.text + "".join(str(tuple(row)) for row in conn.execute("SELECT * FROM event_log"))
    assert "egress_denied" in kept
    assert "secretmail77" not in kept


async def test_a_killed_cores_leftover_is_ended(tmp_path):
    running = tmp_path / "running"
    async with started(tmp_path) as process:
        (mine,) = running.iterdir()
        other = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        try:
            (running / str(other.pid)).write_text(str(time.time() - 3600))  # another program got its number
            (running / "notes").write_text("x")

            assert await asyncio.to_thread(end_leftovers, running) == 1

            assert other.poll() is None
            with pytest.raises(ModuleFailed):
                await look(process)
            assert list(running.iterdir()) == []
        finally:
            os.killpg(other.pid, signal.SIGKILL)
            other.wait()
    assert mine.name.isdigit()


async def test_its_note_is_there_from_the_first_moment(tmp_path, monkeypatch):
    """A Core killed right after the start must find it again."""
    process = build(tmp_path)
    notes = []

    async def asked(method, params):
        notes.extend((tmp_path / "running").iterdir())
        raise ModuleFailed("died")

    monkeypatch.setattr(process, "_request", asked)
    monkeypatch.setattr(module, "_started_at", lambda pid: pytest.fail("ps may not answer"))
    with pytest.raises(ModuleFailed):
        await process.start()
    assert len(notes) == 1


def test_with_no_folder_there_is_nothing_left_over(tmp_path):
    assert end_leftovers(tmp_path / "none") == 0


async def test_no_file_can_hide_its_size(tmp_path):
    """What the folder's watch counts is all a module can keep: no attributes, no resource fork, and the open files it
    has deleted, which nothing sees, are few and small."""
    body = """
        import ctypes, resource
        libc = ctypes.CDLL(None, use_errno=True)
        def tried(what):
            try:
                what()
                return "ok"
            except OSError as error:
                return type(error).__name__
        def attribute():
            if libc.setxattr(b"kept", b"user.x", b"x" * 100, 100, 0, 0):
                raise OSError(ctypes.get_errno(), "refused")
        def fork():
            with open("kept/..namedfork/rsrc", "wb") as file:
                file.write(b"x" * 100)
        def call(name, args, id):
            open("kept", "w").close()
            import shutil, tempfile
            shutil.copy("kept", "copied")
            tempfile.mkdtemp()
            limits = [resource.getrlimit(one) for one in (resource.RLIMIT_NOFILE, resource.RLIMIT_FSIZE)]
            return text(json.dumps([tried(attribute), tried(fork), limits]))
    """
    async with started(tmp_path, body, server={"cwd": "${PLUGIN_DATA}"}) as process:
        attribute, fork, limits = json.loads((await look(process)).text)
    assert (attribute, fork) == ("PermissionError", "PermissionError")
    assert limits == [[256, 256], [100 << 20, 100 << 20]]
