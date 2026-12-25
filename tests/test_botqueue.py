"""#893: what the own Bot API server's queue file keeps of a message that was handled long ago."""

import base64
import os
import stat
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from klepa_core import botapi, botqueue
from klepa_core.botqueue import tidy

# Written by the code of the pinned server itself (td's TQueueBinlog): four messages, the last one not read yet.
WRITTEN = zlib.decompress(
    base64.b64decode(
        "eNrLYWBgYGSAAC5OBhSgBaXLZh3lYJhiWm6plJtaXJyYnqpkVQ1jxmemKFmZ6yglZySWgIRBXMNaHaWS1AogXykjNScnX6mWgeF21LlcEzS7GPHY"
        "BWI3mvwsVEDS8+/////IeqxuJAtWAGlmAu4vh5rpTrr7E5OSUxRS09IzFDKzsnMUcvPyC5Rq9Zozl5ug2cuIx16wGAfPPgUkPeh+MRWJOPEDKMBK"
        "wC8VUDP/HWFkIN07Ofl56QqjxKAhlGrvVQYbg9ISK4G0VIGUlsTZMgwUkPSgp6VUN2BsA2l2AmmpEmqmA+kJKS+/RKEoNTFFoTK1BJS9GSy3JfgC"
        "ANY4Giw="
    )
)
SECRET, UNREAD = b"abcd efgh ijkl mnop", b"not read yet"


@pytest.fixture
def queue(tmp_path):
    path = tmp_path / "tqueue.binlog"
    path.write_bytes(WRITTEN)
    return path


def records(raw):
    at = 0
    while at < len(raw):
        size = struct.unpack_from("<I", raw, at)[0]
        assert zlib.crc32(raw[at : at + size - 4]) == struct.unpack_from("<I", raw, at + size - 4)[0]
        yield raw[at : at + size]
        at += size


def mark(record, *, kind=2314, flags=1, held=b""):
    """A later record in place of `record`, as the server writes one."""
    number = struct.unpack_from("<Q", record, 4)[0]
    raw = struct.pack("<IQiiQ", 32 + len(held), number, kind, flags, 0) + held
    return raw + struct.pack("<I", zlib.crc32(raw))


def names(path):
    return sorted(one.name for one in path.parent.iterdir())


def test_handled_messages_go_and_an_unread_one_stays(queue):
    assert SECRET in WRITTEN
    assert tidy(queue) == "cleaned"
    raw = queue.read_bytes()
    assert not any(words in raw for words in (SECRET, b"hello", b"long long"))
    assert UNREAD in raw
    assert raw == list(records(WRITTEN))[-1]  # byte for byte
    assert names(queue) == [queue.name]
    assert tidy(queue) == "clean"
    assert queue.read_bytes() == raw


@pytest.mark.parametrize("umask", [0o077, 0o022])  # `klepa` itself runs with the first
def test_the_files_mode_is_kept(queue, umask):
    queue.chmod(0o640)
    previous = os.umask(umask)
    try:
        assert tidy(queue) == "cleaned"
    finally:
        os.umask(previous)
    assert stat.S_IMODE(queue.stat().st_mode) == 0o640


def test_the_last_number_is_kept_when_all_is_handled(queue):
    """The server counts on from the mark of the last message."""
    *_, last = records(WRITTEN)
    done = mark(last, held=last[28:44] + bytes(4))
    queue.write_bytes(WRITTEN + done)
    assert tidy(queue) == "cleaned"
    assert queue.read_bytes() == done


def several():
    """Two bots' updates in turns, one with more to it; the first handled after the others came. And what stays."""
    *_, one = records(WRITTEN)
    made = []
    for number, bot, kind in ((1, 42, 2314), (2, 43, 2315), (3, 42, 2314), (4, 43, 2314)):
        held = struct.pack("<qii", bot, 7000 + number, 2000000000) + one[44:-4] + (bytes(8) if kind == 2315 else b"")
        raw = struct.pack("<IQiiQ", 32 + len(held), number, kind, 0, 0) + held
        made.append(raw + struct.pack("<I", zlib.crc32(raw)))
    done = mark(made[0], held=made[0][28:44] + bytes(4))
    return b"".join(made) + done, b"".join([done, *made[1:]])


def test_the_order_stays_and_a_mark_stands_where_its_message_was(queue):
    """The server stops at a number that comes after a higher one, and cuts the file there."""
    raw, left = several()
    queue.write_bytes(raw)
    assert tidy(queue) == "cleaned"
    assert queue.read_bytes() == left
    assert tidy(queue) == "clean"


def test_what_the_server_left_of_its_own_rewriting_goes_too(queue):
    """It takes that file only when the queue itself is not there."""
    beside = queue.with_name("tqueue.binlog.new")
    beside.write_bytes(WRITTEN)
    assert tidy(queue) == "cleaned"
    assert names(queue) == [queue.name]
    queue.rename(beside)
    assert tidy(queue) == "clean"
    assert names(queue) == [beside.name]


def test_an_erased_record_goes_whole(queue):
    first, *_ = records(WRITTEN)
    second = first[:4] + struct.pack("<Q", struct.unpack_from("<Q", first, 4)[0] + 1) + first[12:-4]
    second += struct.pack("<I", zlib.crc32(second))
    queue.write_bytes(first + second + mark(first, kind=-2))
    assert tidy(queue) == "cleaned"
    assert queue.read_bytes() == second


first, *_, last = records(WRITTEN)


@pytest.mark.parametrize(
    "raw",
    [
        WRITTEN + b"\x01",
        WRITTEN + bytes(40),
        WRITTEN + struct.pack("<I", 4096) + b"x" * 60,
        WRITTEN[:60] + b"?" + WRITTEN[61:],
        WRITTEN + mark(last, kind=99),
        WRITTEN + mark(last, kind=-3),
        WRITTEN + mark(last, flags=2),
        WRITTEN + mark(last, flags=0),
        first + mark(last, kind=-2),
        b"another form of file" * 9,
    ],
)
def test_a_file_with_anything_unknown_is_left_as_it_is(queue, raw):
    queue.write_bytes(raw)
    assert tidy(queue) == "left: unknown"
    assert queue.read_bytes() == raw
    assert names(queue) == [queue.name]


def test_what_was_not_written_right_never_takes_its_place(queue, monkeypatch):
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(len(data))))
    assert tidy(queue) == "left: ValueError"
    assert queue.read_bytes() == WRITTEN
    assert names(queue) == [queue.name]


def test_a_full_disk_leaves_all_as_it_was(queue, monkeypatch):
    def full(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "write", full)
    assert tidy(queue) == "left: OSError"
    assert queue.read_bytes() == WRITTEN
    assert names(queue) == [queue.name]


def test_a_file_the_server_still_has_is_left(queue):
    """Its lock is the one the server takes: fcntl's, on the whole file."""
    code = "import fcntl,sys,time; f=open(sys.argv[1],'r+b'); fcntl.lockf(f,fcntl.LOCK_EX); print('ok',flush=True); "
    holder = subprocess.Popen([sys.executable, "-c", code + "time.sleep(60)", str(queue)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline() == b"ok\n"
        assert tidy(queue) == "left: in use"
    finally:
        holder.kill()
        holder.communicate()
    assert queue.read_bytes() == WRITTEN
    assert tidy(queue) == "cleaned"


def test_no_file_a_link_and_a_huge_one(queue, tmp_path, monkeypatch):
    assert tidy(tmp_path / "none") == "clean"
    link = tmp_path / "link"
    link.symlink_to(queue)
    assert tidy(link) == "left: OSError"
    monkeypatch.setattr(botqueue, "MOST_BYTES", 100)
    assert tidy(queue) == "left: too big"
    assert queue.read_bytes() == WRITTEN


def test_the_real_server_takes_the_file(queue, tmp_path, unused_tcp_port):
    """The pinned server itself, with no bot and no account: it reads the queue at its start and calls nobody."""
    runtime = os.environ.get("KLEPA_TEST_RUNTIME")
    program = botapi.binary(Path(runtime).parent / "botapi") if runtime else None
    if program is None or not program.exists():
        pytest.skip("no built Bot API server here")
    queue.write_bytes(several()[0])
    assert tidy(queue) == "cleaned"
    raw, log = queue.read_bytes(), tmp_path / "log"
    with log.open("wb") as out:
        argv = [str(program), "--local", "--api-id=1", f"--api-hash={'0' * 32}", "--http-ip-address=127.0.0.1"]
        argv += [f"--http-port={unused_tcp_port}", f"--dir={tmp_path}", "--verbosity=2"]
        server = subprocess.Popen(argv, stdout=out, stderr=out)
        try:
            until = time.monotonic() + 20
            while b"TQueue events" not in log.read_bytes() and time.monotonic() < until and server.poll() is None:
                time.sleep(0.1)
            assert tidy(queue) == "left: in use"
        finally:
            server.terminate()
            code = server.wait(20)
    said = log.read_text(errors="replace")
    assert code == 0
    assert "Loaded 4 TQueue events" in said
    assert "Truncate" not in said
    assert "Failed" not in said
    assert queue.read_bytes() == raw
