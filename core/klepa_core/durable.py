"""Durable file primitives for macOS (docs/architecture.md: Storage).

Plain fsync on macOS does not flush the disk cache, so every durable write uses F_FULLFSYNC.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import os
import sys
from collections.abc import Callable
from pathlib import Path

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# File systems that do not support F_FULLFSYNC answer with one of these.
_FULLFSYNC_UNSUPPORTED = frozenset({errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY})


def full_fsync(fd: int) -> None:
    """Flush a file descriptor to stable storage with F_FULLFSYNC.

    Falls back to fsync only where F_FULLFSYNC does not exist or the file system does not support it.
    A real I/O error propagates: downgrading it silently would hide lost data.
    """
    command = getattr(fcntl, "F_FULLFSYNC", None)
    if command is None:
        os.fsync(fd)
        return
    try:
        fcntl.fcntl(fd, command)
    except OSError as exc:
        if exc.errno not in _FULLFSYNC_UNSUPPORTED:
            raise
        os.fsync(fd)


def fsync_dir(directory: Path) -> None:
    """Make a new directory entry durable."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        full_fsync(fd)
    finally:
        os.close(fd)


def make_dirs_durably(root: Path, relative: str, mode: int = 0o700) -> Path:
    """Create `root/relative` level by level, flushing each parent that got a new entry.

    Without the parent flush, a power loss could lose a brand-new directory, and with it the files inside.
    """
    current = Path(root)
    for part in Path(relative).parts:
        child = current / part
        try:
            child.mkdir(mode=mode)
        except FileExistsError:
            pass
        else:
            fsync_dir(current)
        current = child
    return current


def write_exclusive(directory: Path, name: str, data: bytes, mode: int = 0o600) -> Path:
    """Create `directory/name` with O_EXCL, write `data`, flush the file and the directory.

    Raises FileExistsError if the name exists (a symlink included) and ValueError if
    `name` is not a single path component inside `directory`.
    """
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        raise ValueError(f"not a single file name: {name!r}")
    directory = Path(directory)
    target = directory / name
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        full_fsync(fd)
    finally:
        os.close(fd)
    fsync_dir(directory)
    return target


def partial_name(name: str) -> str:
    """Temporary name used while writing `name`; short and fixed per final name."""
    return ".partial-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def write_new_atomically(directory: Path, name: str, data: bytes, mode: int = 0o600) -> Path:
    """Write through a temporary file and rename, so `name` only ever appears complete.

    Used where a retry after a crash writes the same name again (the documents folder).
    Raises FileExistsError if `name` already exists; never replaces it.
    """
    directory = Path(directory)
    temp = directory / partial_name(name)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temp)
    write_exclusive(directory, temp.name, data, mode)
    target = directory / name
    if target.exists() or target.is_symlink():
        os.unlink(temp)
        raise FileExistsError(str(target))
    os.rename(temp, target)
    fsync_dir(directory)
    return target


def replace_atomically(path: Path, data: bytes, mode: int = 0o600, *, still: Callable[[], bool] = lambda: True) -> bool:
    """Write `path` anew through a temporary file and a rename, so it is only ever the old file or the new one whole
    (#392: an expired record's card). Unlike `write_new_atomically`, it replaces what is there. `still` is asked right
    before the rename: when it says no, the file stays as it is, and the answer is False."""
    directory, name = Path(path).parent, Path(path).name
    temp = directory / partial_name(name)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temp)
    write_exclusive(directory, temp.name, data, mode)  # synced before the rename
    if not still():
        os.unlink(temp)
        return False
    os.rename(temp, directory / name)
    fsync_dir(directory)
    return True


CLONE_NOFOLLOW = 0x0001  # clonefile(2): never through a link
CHUNK = 1024 * 1024  # files up to 2 GB (an own Bot API server, 2026-12-05) are read and written in chunks of this


def sha256_of(path: Path) -> str:
    """The file's sha256, read in chunks: a big original is never held in memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def copy_exclusive(directory: Path, name: str, source: Path, mode: int = 0o600) -> str:
    """As `write_exclusive`, with the bytes copied from `source` in chunks; the sha256 of what was written."""
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        raise ValueError(f"not a single file name: {name!r}")
    directory = Path(directory)
    digest = hashlib.sha256()
    fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode)
    try:
        with open(source, "rb") as file:
            while chunk := file.read(CHUNK):
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
        full_fsync(fd)
    finally:
        os.close(fd)
    fsync_dir(directory)
    return digest.hexdigest()


def _clone(source: Path, target: Path) -> None:
    """macOS's clonefile(2): a copy-on-write copy that takes no room; OSError where it cannot be made."""
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "no clonefile here")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.clonefile(os.fsencode(source), os.fsencode(target), CLONE_NOFOLLOW) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def copy_new_atomically(directory: Path, name: str, source: Path, mode: int = 0o600) -> str:
    """As `write_new_atomically`, copying `source` in chunks; the sha256 of what was written."""
    directory = Path(directory)
    temp = directory / partial_name(name)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temp)
    try:  # on one APFS volume a clone: the same blocks until one side changes (the owner, 2026-12-06)
        _clone(source, temp)
        os.chmod(temp, mode)
        digest = sha256_of(temp)
        fsync_dir(directory)
    except OSError:  # another volume, another file system, no clonefile: the bytes are copied
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        digest = copy_exclusive(directory, temp.name, source, mode)
    target = directory / name
    if target.exists() or target.is_symlink():
        os.unlink(temp)
        raise FileExistsError(str(target))
    os.rename(temp, target)
    fsync_dir(directory)
    return digest
