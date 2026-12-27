"""One file that a module hands over to Core (#986): it writes it into the folder `out` of its own, which Core makes
anew before the call, and names it in its answer. The module runs on while Core takes it, and may have been got the
better of by what it read. So Core follows no link there, takes only a plain file that has no other name, and works on
with its own copy alone."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

MAX_FILE = 10 << 20
OUT = "out"
_PIECE = 1 << 20
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class FileRefused(Exception):
    """What is there is not taken. The text is of Core's own, for the log."""


def prepare(data_dir: Path) -> None:
    """An empty `out`. FileRefused when it cannot be: a module that runs may fill it at any moment."""
    try:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _gone(data_dir / OUT)
        (data_dir / OUT).mkdir(mode=0o700)
    except OSError as error:
        raise FileRefused(f"no empty folder: {type(error).__name__}") from None


def empty(data_dir: Path) -> bool:
    """Whether `out` is gone with all in it. Of a module that goes on writing it cannot be promised."""
    try:
        _gone(data_dir / OUT)
    except OSError:
        return False
    return True


def take(data_dir: Path, name: str, target: Path, most: int = MAX_FILE) -> int:
    """Copies the file to `target`, a new file of Core's, and gives its size."""
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise FileRefused("not a bare name")
    held: list[int] = []
    try:
        held.append(os.open(data_dir, _FOLDER))
        held.append(os.open(OUT, _FOLDER, dir_fd=held[-1]))
        held.append(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=held[-1]))
        found = os.fstat(held[-1])
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
            raise FileRefused("not a plain file of its own")
        if found.st_size > most:
            raise FileRefused("too large")
        return _copied(held[-1], target, most)
    except OSError as error:
        raise FileRefused(type(error).__name__) from None
    finally:
        for fd in held:
            os.close(fd)


def _copied(source: int, target: Path, most: int) -> int:
    size = 0
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as copy:
        while size <= most and (piece := os.read(source, _PIECE)):
            size += len(piece)
            copy.write(piece)
    if size > most:  # it has grown since
        target.unlink()
        raise FileRefused("too large")
    return size


def _gone(path: Path) -> None:
    """What is locked stays: this is no more than one try, while the module may still run."""
    try:
        folder = stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return
    if folder:
        shutil.rmtree(path)
    else:
        path.unlink()
