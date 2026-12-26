"""Removing what something in a sandbox wrote: all of it, and nothing else (finding I4)."""

import os
import shutil
import stat

import pytest

from klepa_core.processing import removal
from klepa_core.processing.removal import remove

flags = pytest.mark.skipif(not hasattr(os, "lchflags"), reason="macOS: files may be marked unchangeable")


@pytest.fixture
def folder(tmp_path):
    made = tmp_path / "jobs" / "7"
    (made / "a" / "b").mkdir(parents=True)
    (made / "a" / "b" / "file").write_bytes(b"x")
    yield made
    for root, folders, _ in os.walk(tmp_path):
        for name in folders:
            os.chmod(os.path.join(root, name), 0o700)


def test_what_is_locked_goes_and_the_folder_above_is_left_as_it_was(folder):
    (folder / "a" / "b").chmod(0)
    (folder / "a").chmod(stat.S_IRUSR | stat.S_IXUSR)
    folder.chmod(0)
    folder.parent.chmod(0o750)
    remove(folder)
    assert not folder.exists()
    assert stat.S_IMODE(folder.parent.stat().st_mode) == 0o750


@flags
def test_what_is_unchangeable_goes(folder, tmp_path):
    (folder / "a" / "link").symlink_to(tmp_path)
    os.lchflags(folder / "a" / "link", stat.UF_IMMUTABLE)
    (folder / "a" / "b" / "file").chmod(0)  # so that it cannot be opened either
    for path in (folder / "a" / "b" / "file", folder / "a" / "b", folder / "a", folder):
        os.chflags(path, stat.UF_IMMUTABLE)
    remove(folder)
    assert not os.path.lexists(folder)
    assert tmp_path.exists()


def test_nothing_there_is_no_error(tmp_path):
    remove(tmp_path / "none")


def test_a_link_in_its_place_is_not_followed(tmp_path):
    (tmp_path / "other").mkdir()
    (tmp_path / "7").symlink_to(tmp_path / "other")
    with pytest.raises(OSError):  # noqa: PT011 (which one is the system's to say)
        remove(tmp_path / "7")
    assert (tmp_path / "other").exists()


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_folder_swapped_for_a_link_leads_nowhere(folder, tmp_path, monkeypatch, when):
    """The clean-up stays inside its folder, whatever is there by the time of the second try."""
    other = tmp_path / "other"
    (other / "b").mkdir(parents=True)
    (other / "b" / "file").write_text("precious")
    (other / "b" / "file").chmod(0o640)
    (other / "b").chmod(0o500)
    if hasattr(os, "lchflags"):
        os.chflags(other / "b" / "file", stat.UF_IMMUTABLE)
    (folder / "a" / "b").chmod(0)
    unlock = removal._unlock

    def swap():
        (folder / "a").rename(folder / "moved")
        (folder / "a").symlink_to(other)

    def unlocking(name, at, deeper):
        if name == folder.name and when == "before":
            swap()
        unlock(name, at, deeper)
        if name == folder.name and when == "after":
            swap()

    monkeypatch.setattr(removal, "_unlock", unlocking)
    try:
        remove(folder)
        assert not folder.exists()
        assert (other / "b" / "file").read_text() == "precious"
        assert stat.S_IMODE((other / "b" / "file").stat().st_mode) == 0o640
        assert stat.S_IMODE((other / "b").stat().st_mode) == 0o500
        if hasattr(os, "lchflags"):
            assert (other / "b" / "file").stat().st_flags & stat.UF_IMMUTABLE
    finally:
        if hasattr(os, "lchflags"):
            os.chflags(other / "b" / "file", 0)


def test_a_deep_tree_is_no_crash(folder):
    """Locked further down than Core looks: it stays, as an error the caller knows. The rest is no matter of depth."""
    at = os.open(folder / "a", os.O_RDONLY)
    for _ in range(150):
        os.mkdir("d", dir_fd=at)
        below = os.open("d", os.O_RDONLY, dir_fd=at)
        os.close(at)
        at = below
    os.mkdir("locked", dir_fd=at)
    os.mkdir("inside", dir_fd=(inner := os.open("locked", os.O_RDONLY, dir_fd=at)))
    os.fchmod(inner, 0)
    with pytest.raises(PermissionError):
        remove(folder)
    os.fchmod(inner, 0o700)
    os.close(inner)
    os.close(at)
    shutil.rmtree(folder)
