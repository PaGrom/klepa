"""What the own Bot API server keeps of a message that was handled (#893).

The server writes each update into `tqueue.binlog` and only ever adds to it: a handled one is marked by one more record,
and its words stay until the file is over 50 KB and five times what is still unread. That may take weeks, and a start
of the server does not shorten it. A password sent for a linking stays there as long. So `botapi serve` writes the file
anew before the server starts, as the server itself does when it has grown (Binlog::do_reindex): the newest record of
each number, byte for byte. Never while the server runs, and a file with anything unknown in it is left as it is.

The form of the file is the pinned server's (`botapi.COMMIT`: td/tddb/td/db/binlog and TQueue.cpp). A new pin needs
`test_the_real_server_takes_the_file` run, and the file in tests/test_botqueue.py written anew.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import stat
import struct
import zlib
from pathlib import Path

from .durable import partial_name, replace_atomically

QUEUE_FILE = "tqueue.binlog"
MOST_BYTES = 64 * 1024 * 1024  # more is no family's queue, and the server waits for this
# a record: its size, its number, its type, its flags, 8 unused bytes; what it holds; the CRC-32 of all before
HEAD, TAIL = struct.Struct("<IQiiQ"), struct.Struct("<I")
UPDATES, ERASED = (2314, 2315), -2  # the types
ADDED, IN_PLACE = 0, 1  # the flags: a new number; in place of an earlier record with the same one


def _live(raw: bytes) -> dict[int, bytes] | None:
    """The newest record of each number, in their order; None if there is anything the server would not write."""
    found: dict[int, bytes] = {}
    at = last = 0
    while at < len(raw):
        if len(raw) - at < HEAD.size + TAIL.size:
            return None
        size, number, kind, flags, _ = HEAD.unpack_from(raw, at)
        record = raw[at : at + size]
        if size < HEAD.size + TAIL.size or len(record) != size:
            return None
        if zlib.crc32(record[: -TAIL.size]) != TAIL.unpack(record[-TAIL.size :])[0]:
            return None
        if number in found and flags == IN_PLACE and kind in (*UPDATES, ERASED):
            if kind == ERASED:
                del found[number]
            else:
                found[number] = record  # a dict keeps its place
        elif number > last and flags in (ADDED, IN_PLACE) and kind in UPDATES:
            found[number] = record  # with IN_PLACE: a file written anew keeps the records as they were
            last = number
        else:
            return None
        at += size
    return found


def tidy(path: Path) -> str:
    """Write the queue anew without what was handled; how it went. Before the server starts, and never in its way."""
    temp = path.with_name(partial_name(path.name))
    try:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()
        with open(os.open(path, os.O_RDWR | os.O_NOFOLLOW), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                return "left: not a file"
            if info.st_size > MOST_BYTES:
                return "left: too big"
            try:
                fcntl.lockf(file, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the server's own lock; held until the file is new
            except OSError:
                return "left: in use"
            # the server's own, of a rewriting it did not finish: it takes that one only when the queue is not there
            path.with_name(f"{path.name}.new").unlink(missing_ok=True)
            raw = file.read()
            live = _live(raw)
            if live is None:
                return "left: unknown"
            anew = b"".join(live.values())
            if anew == raw:
                return "clean"

            def right() -> bool:
                temp.chmod(stat.S_IMODE(info.st_mode))  # as it was, whatever the umask
                return temp.read_bytes() == anew

            if not replace_atomically(path, anew, still=right):
                raise ValueError("not what was written")
            return "cleaned"
    except FileNotFoundError:
        return "clean"
    except Exception as exc:  # never its text, which may hold a message's
        with contextlib.suppress(OSError):
            temp.unlink()
        return f"left: {type(exc).__name__}"
