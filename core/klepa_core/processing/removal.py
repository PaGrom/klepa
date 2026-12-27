"""Removing a folder that something in a sandbox wrote (finding I4), even what is hard to remove: a folder without the
owner's rights, a file marked unchangeable. The clean-up stays inside that folder: each step is by the open folder it is
in, none by a path below it, and none follows a link."""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import stat
import sys
from pathlib import Path

_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PLACE = getattr(os, "O_PATH", 0)  # Linux: opens a folder nobody has rights on
_DEEPEST = 100  # each level holds a folder open; what is locked further down stays, and the removal says so


def remove(folder: Path) -> None:
    """The folder with all in it. What is locked is unlocked and the removal tried once more; OSError when that is not
    enough."""
    if not os.path.lexists(folder):
        return
    try:
        shutil.rmtree(folder)  # by open folders itself, wherever Core runs
    except PermissionError:
        parent = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _unlock(folder.name, parent, _DEEPEST)
            shutil.rmtree(folder.name, dir_fd=parent)
        finally:
            os.close(parent)


def _unlock(name: str, at: int, deeper: int) -> None:
    """`name` in the open folder `at`, and all below it: no flags, and the owner's rights on a folder."""
    with contextlib.suppress(OSError):
        _clear_flags(name, at)
        if not stat.S_ISDIR(os.stat(name, dir_fd=at, follow_symlinks=False).st_mode):
            return
        _open_up(name, at)
        if not deeper:
            return
        folder = os.open(name, _FOLDER, dir_fd=at)
        try:
            for entry in os.listdir(folder):
                _unlock(entry, folder, deeper - 1)
        finally:
            os.close(folder)


def _open_up(name: str, at: int) -> None:
    if os.chmod in os.supports_follow_symlinks:
        os.chmod(name, stat.S_IRWXU, dir_fd=at, follow_symlinks=False)
        return
    held = os.open(name, _PLACE | _FOLDER, dir_fd=at)  # Linux, where only the tests run
    try:
        os.chmod(f"/proc/self/fd/{held}", stat.S_IRWXU)
    finally:
        os.close(held)


class _Attributes(ctypes.Structure):
    """macOS's `struct attrlist`: which attributes a call is about."""

    _fields_ = (
        ("count", ctypes.c_ushort),
        ("reserved", ctypes.c_uint16),
        *((group, ctypes.c_uint32) for group in ("common", "volume", "folder", "file", "fork")),
    )


_FLAGS = 0x00040000  # ATTR_CMN_FLAGS
_NO_FOLLOW = 0x00000001  # FSOPT_NOFOLLOW


def _clear_flags(name: str, at: int) -> None:
    """Python's own chflags goes by path only, and a file without rights cannot be opened for fchflags."""
    if sys.platform != "darwin":
        return
    call = ctypes.CDLL(None, use_errno=True).setattrlistat
    call.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.POINTER(_Attributes),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
    )
    which, none = _Attributes(count=5, common=_FLAGS), ctypes.c_uint32(0)
    if call(at, os.fsencode(name), ctypes.byref(which), ctypes.byref(none), ctypes.sizeof(none), _NO_FOLLOW) != 0:
        raise OSError(ctypes.get_errno(), "flags")
