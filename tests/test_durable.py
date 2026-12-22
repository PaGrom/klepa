import errno
import fcntl
import os
import stat
import sys

import pytest

from klepa_core import durable
from klepa_core.durable import full_fsync, make_dirs_durably, partial_name, write_exclusive, write_new_atomically

pytestmark = pytest.mark.flushes  # the real flushes: tests/conftest.py turns them off elsewhere


def test_write_exclusive_creates_private_file(tmp_path):
    path = write_exclusive(tmp_path, "a.bin", b"hello")
    assert path == tmp_path / "a.bin"
    assert path.read_bytes() == b"hello"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_exclusive_refuses_existing_name(tmp_path):
    write_exclusive(tmp_path, "a.bin", b"one")
    with pytest.raises(FileExistsError):
        write_exclusive(tmp_path, "a.bin", b"two")
    assert (tmp_path / "a.bin").read_bytes() == b"one"


@pytest.mark.parametrize("bad", ["../x", "sub/x", "/etc/x", "", ".", "..", "a\x00b"])
def test_write_exclusive_rejects_names_leaving_directory(tmp_path, bad):
    with pytest.raises(ValueError, match="not a single file name"):
        write_exclusive(tmp_path, bad, b"x")


def test_write_exclusive_does_not_follow_symlink(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_bytes(b"keep")
    (tmp_path / "link").symlink_to(target)
    with pytest.raises(FileExistsError):
        write_exclusive(tmp_path, "link", b"overwrite")
    assert target.read_bytes() == b"keep"


def test_full_fsync_accepts_regular_file(tmp_path):
    fd = os.open(tmp_path / "f", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        os.write(fd, b"x")
        full_fsync(fd)
    finally:
        os.close(fd)


def test_write_new_atomically_replaces_stale_partial_and_refuses_existing(tmp_path):
    (tmp_path / partial_name("doc.pdf")).write_bytes(b"half from a crash")
    path = write_new_atomically(tmp_path, "doc.pdf", b"complete")
    assert path.read_bytes() == b"complete"
    assert not (tmp_path / partial_name("doc.pdf")).exists()
    with pytest.raises(FileExistsError):
        write_new_atomically(tmp_path, "doc.pdf", b"other")
    assert path.read_bytes() == b"complete"


def _failing_fcntl(code):
    def fail(fd, command):
        raise OSError(code, os.strerror(code))

    return fail


def test_full_fsync_raises_a_real_io_error(tmp_path, monkeypatch):
    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)  # present on Linux runners too
    monkeypatch.setattr(fcntl, "fcntl", _failing_fcntl(errno.EIO))
    fd = os.open(tmp_path / "f", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        with pytest.raises(OSError, match=os.strerror(errno.EIO)) as info:
            full_fsync(fd)
        assert info.value.errno == errno.EIO
    finally:
        os.close(fd)


@pytest.mark.parametrize("code", [errno.ENOTSUP, errno.EINVAL])
def test_full_fsync_falls_back_to_fsync_where_unsupported(tmp_path, monkeypatch, code):
    flushed = []
    monkeypatch.setattr(fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", _failing_fcntl(code))
    monkeypatch.setattr(os, "fsync", flushed.append)
    fd = os.open(tmp_path / "f", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        full_fsync(fd)
    finally:
        os.close(fd)
    assert flushed == [fd]


def test_make_dirs_durably_flushes_each_parent_that_got_a_new_entry(tmp_path, monkeypatch):
    flushed = []
    monkeypatch.setattr(durable, "fsync_dir", flushed.append)
    path = make_dirs_durably(tmp_path, "2026/10")
    assert path == tmp_path / "2026" / "10"
    assert path.is_dir()
    assert flushed == [tmp_path, tmp_path / "2026"]
    flushed.clear()
    make_dirs_durably(tmp_path, "2026/11")
    assert flushed == [tmp_path / "2026"]


def test_copy_new_atomically_streams_and_returns_the_digest(tmp_path, monkeypatch):
    """Own Bot API server (2026-12-05): files up to 2 GB are copied in chunks, never read whole."""
    import hashlib
    from pathlib import Path

    source = tmp_path / "source.bin"
    data = os.urandom(3 * 1024 * 1024 + 17)
    source.write_bytes(data)
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(AssertionError("read whole")))
    target_dir = tmp_path / "out"
    target_dir.mkdir()
    digest = durable.copy_new_atomically(target_dir, "copy.bin", source)
    assert digest == hashlib.sha256(data).hexdigest()
    assert durable.sha256_of(target_dir / "copy.bin") == digest
    assert stat.S_IMODE(os.stat(target_dir / "copy.bin").st_mode) == 0o600
    with pytest.raises(FileExistsError):
        durable.copy_new_atomically(target_dir, "copy.bin", source)


@pytest.mark.skipif(sys.platform != "darwin", reason="clonefile(2) is macOS's")
def test_a_copy_on_the_same_disk_is_a_clone_and_takes_no_room(tmp_path, monkeypatch):
    """The owner, 2026-12-06: two full copies of a 1.7 GB archive were too much. On one APFS volume the copy is a
    clone: the same blocks until one side changes."""
    import hashlib

    source = tmp_path / "source.bin"
    data = os.urandom(1 << 20)
    source.write_bytes(data)
    cloned = []
    real = durable._clone
    monkeypatch.setattr(durable, "_clone", lambda src, dst: cloned.append(dst) or real(src, dst))
    monkeypatch.setattr(durable, "copy_exclusive", lambda *a, **k: pytest.fail("copied, not cloned"))
    (tmp_path / "out").mkdir()
    digest = durable.copy_new_atomically(tmp_path / "out", "copy.bin", source)
    assert digest == hashlib.sha256(data).hexdigest()
    assert (tmp_path / "out" / "copy.bin").read_bytes() == data
    assert len(cloned) == 1
    assert stat.S_IMODE(os.stat(tmp_path / "out" / "copy.bin").st_mode) == 0o600
    (tmp_path / "out" / "copy.bin").write_bytes(b"changed")  # one side changes: the other keeps its bytes
    assert source.read_bytes() == data


def test_where_a_clone_cannot_be_made_the_bytes_are_copied(tmp_path, monkeypatch):
    import errno as errnos
    import hashlib

    source = tmp_path / "source.bin"
    source.write_bytes(b"abc" * 1000)

    def refuse(src, dst):
        raise OSError(errnos.EXDEV, "another volume")

    monkeypatch.setattr(durable, "_clone", refuse)
    (tmp_path / "out").mkdir()
    digest = durable.copy_new_atomically(tmp_path / "out", "copy.bin", source)
    assert digest == hashlib.sha256(b"abc" * 1000).hexdigest()
    assert (tmp_path / "out" / "copy.bin").read_bytes() == b"abc" * 1000


def test_replace_atomically_overwrites_and_leaves_no_partial(tmp_path):
    """#392: an expired record's card is replaced in place, never seen half-written."""
    target = tmp_path / "ev00.card.json"
    target.write_bytes(b"old")
    durable.replace_atomically(target, b"new")
    assert target.read_bytes() == b"new"
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert sorted(path.name for path in tmp_path.iterdir()) == ["ev00.card.json"]
    durable.replace_atomically(tmp_path / "fresh.json", b"first")
    assert (tmp_path / "fresh.json").read_bytes() == b"first"
