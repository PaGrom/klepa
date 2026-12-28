"""A file a module hands over (#986): what Core takes from the module's folder, and what it does not."""

import asyncio
import json
import os
import stat

import pytest

from fakereaders import PlainRunner, processing_config
from hub_stand import HEAD, FakeProcess, Stand
from klepa_core.host.tools import ToolRefused
from klepa_core.modules import files
from klepa_core.modules import hub as hub_module
from klepa_core.modules.files import FileRefused, empty, prepare, take
from klepa_core.modules.hub import FAILED
from klepa_core.modules.opener import Opener
from klepa_core.modules.process import Answer
from klepa_core.modules.released import RELEASED
from klepa_core.processing.readers import Pages, ReaderFailed, Readers


@pytest.fixture
def data(tmp_path):
    folder = tmp_path / "data"
    prepare(folder)  # a module that never ran has no folder yet
    (tmp_path / "secret").write_bytes(b"not the module's")
    return folder


def test_a_good_file_arrives_whole(data, tmp_path):
    (data / "out" / "file").write_bytes(b"x" * 300_000)
    (data / "out" / "file").chmod(0o644)
    assert take(data, "file", tmp_path / "taken") == 300_000
    assert (tmp_path / "taken").read_bytes() == b"x" * 300_000
    assert stat.S_IMODE((tmp_path / "taken").stat().st_mode) == 0o600
    empty(data)
    assert list(data.iterdir()) == []


def linked(data, tmp_path):
    (data / "out" / "file").symlink_to(tmp_path / "secret")


def linked_hard(data, tmp_path):
    os.link(tmp_path / "secret", data / "out" / "file")


def out_linked(data, tmp_path):
    (data / "out").rmdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "file").write_bytes(b"not the module's")
    (data / "out").symlink_to(tmp_path / "elsewhere")


def piped(data, tmp_path):
    os.mkfifo(data / "out" / "file")


def a_folder(data, tmp_path):
    (data / "out" / "file").mkdir()


def nothing(data, tmp_path):
    pass


def too_large(data, tmp_path):
    (data / "out" / "file").write_bytes(b"x" * 1001)


@pytest.mark.parametrize("bad", [linked, linked_hard, out_linked, piped, a_folder, nothing, too_large])
def test_what_is_no_plain_file_of_its_own_is_not_taken(data, tmp_path, bad):
    bad(data, tmp_path)
    with pytest.raises(FileRefused):
        take(data, "file", tmp_path / "taken", 1000)
    assert not (tmp_path / "taken").exists()
    empty(data)
    assert not os.path.lexists(data / "out")
    assert (tmp_path / "secret").read_bytes() == b"not the module's"


@pytest.mark.parametrize("name", ["", ".", "..", "../secret", "a/b", "/etc/hosts", "a\0b"])
def test_a_name_is_no_path(data, tmp_path, name):
    with pytest.raises(FileRefused):
        take(data, name, tmp_path / "taken")


def test_a_file_that_grows_while_it_is_taken_is_stopped(data, tmp_path, monkeypatch):
    (data / "out" / "file").write_bytes(b"x" * 900)
    true = os.fstat

    def then_it_grows(fd):
        found = true(fd)
        with (data / "out" / "file").open("ab") as more:
            more.write(b"x" * 5000)
        return found

    monkeypatch.setattr(files.os, "fstat", then_it_grows)
    with pytest.raises(FileRefused):
        take(data, "file", tmp_path / "taken", 1000)
    assert not (tmp_path / "taken").exists()


def test_what_lies_there_goes_and_links_are_not_followed(data, tmp_path):
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "file").write_bytes(b"stays")
    (data / "out").rmdir()
    (data / "out").symlink_to(tmp_path / "kept")
    prepare(data)
    assert not (data / "out").is_symlink()
    assert list((data / "out").iterdir()) == []
    (data / "out" / "deep").mkdir()
    (data / "out" / "deep" / "link").symlink_to(tmp_path / "kept")
    prepare(data)
    assert list((data / "out").iterdir()) == []
    assert stat.S_IMODE((data / "out").stat().st_mode) == 0o700
    assert (tmp_path / "kept" / "file").read_bytes() == b"stays"
    (data / "out").rmdir()
    (data / "out").write_bytes(b"a file")
    prepare(data)
    assert (data / "out").is_dir()


def test_a_module_that_fills_it_again_meanwhile_is_refused(data, monkeypatch):
    true = files._gone

    def and_back(path):
        true(path)
        path.mkdir()

    monkeypatch.setattr(files, "_gone", and_back)
    with pytest.raises(FileRefused):
        prepare(data)


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="macOS: files may be marked unchangeable")
def test_what_the_module_locked_is_left_alone(data):
    """While the module may still run, one try is all."""
    (data / "out" / "a").mkdir(parents=True)
    locked = data / "out" / "a" / "file"
    locked.write_bytes(b"x")
    os.chflags(locked, stat.UF_IMMUTABLE)
    try:
        assert not empty(data)
        assert locked.stat().st_flags & stat.UF_IMMUTABLE
        with pytest.raises(FileRefused):
            prepare(data)
    finally:
        os.chflags(locked, 0)


# --- the whole way: the hub, a module that writes a file, the readers ---

BILL = (
    b"%PDF-1.4 The gas bill of December is 54 euros and 20 cents, to be paid until the tenth of January, please, "
    b"by transfer to the account that is named below."
)
ONE = {"id": "77.9", "number": 1}
FILE = {
    "name": "look",
    "description": "A file.",
    "inputSchema": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "number": {"type": "integer"}, "part": {"type": "integer"}},
        "required": ["id", "number"],
    },
}


class Mail(Stand):
    """A hub whose module `demo` stands for the mail module, with the readers of files."""

    def __init__(self, conn, root, monkeypatch):
        super().__init__(conn, root)
        self.files, self.gives = {}, {"path": "file", "name": "bill.pdf", "kind": "application/pdf"}
        self.jobs = root / "jobs"
        self.jobs.mkdir()
        self.readers = Readers(processing_config(root), PlainRunner())
        self.hub.opener = Opener(self.readers, self.jobs, clock=lambda: self.now)
        monkeypatch.setattr("hub_stand.LOOK", FILE)
        self.bundle = self.install("member")
        monkeypatch.setattr(hub_module, "HANDS_OVER", ("demo", "look"))
        monkeypatch.setitem(RELEASED, "demo", {self.bundle.sha256})

    async def answer(self, process, args):
        data = self.files.get((args["id"], args["number"]), BILL)
        (process.data_dir / "out" / "file").write_bytes(data)
        return Answer("Fetched.", error=False, file=self.gives)

    async def open(self, run="run-1", attempt="", **args):
        shown = await self.hub.call("member", run, "demo_look", json.dumps(ONE | args), attempt=attempt)
        assert list(self.jobs.iterdir()) == []
        assert not [one for one in self.made if (one.data_dir / "out").exists()]
        return shown

    def fetches(self):
        return sum(len(one.calls) for one in self.made)


@pytest.fixture
def mail(core_db, tmp_path, monkeypatch):
    return Mail(core_db[1], tmp_path, monkeypatch)


async def test_a_pdf_of_a_mail_is_read_and_nothing_stays(mail):
    shown = await mail.open()
    assert shown.text.startswith(HEAD + "File: bill.pdf\n\n")
    assert "54 euros" in shown.text
    assert (shown.stub, shown.error) == ("[klepa module] demo_look", False)
    [(tool, outcome, size)] = mail.log()
    assert (tool, outcome) == ("look", "ok")
    assert size == len(shown.text.removeprefix(HEAD).encode())
    assert [row["args"] for row in mail.conn.execute("SELECT args FROM module_call")] == [
        None
    ]  # as a mail that was read


async def test_a_long_one_comes_in_parts_without_a_second_fetch(mail):
    mail.files["77.9", 1] = b"one " * 6000
    mail.gives = mail.gives | {"name": "notes.txt"}
    first = await mail.open(attempt="a")
    assert "This is part 1 of 3." in first.text
    third = await mail.open(attempt="a", part=3)
    assert "This is part 3 of 3." in third.text
    assert mail.fetches() == 1
    assert [size > 1000 for _, _, size in mail.log()] == [True, True]  # each counts as a stranger's words
    assert (await mail.open(attempt="a", part=4)).text == FAILED + HEAD + "The file has 3 parts."
    await mail.open(attempt="b")
    assert mail.fetches() == 2
    mail.now += 1000
    await mail.open(attempt="a", part=2)
    assert mail.fetches() == 3


async def test_five_files_a_turn(mail):
    mail.files = {("77.9", number): b"short" for number in range(1, 8)}
    mail.gives = mail.gives | {"name": "a.txt"}
    for number in range(1, 6):
        assert not (await mail.open(number=number)).error
    sixth = await mail.open(number=6)
    assert sixth.error
    assert "5 files are the most" in sixth.text
    assert not (await mail.open(number=2)).error
    assert mail.fetches() == 5


async def test_a_turn_reads_only_its_share(mail):
    mail.gives = mail.gives | {"name": "a.txt"}
    mail.files["77.9", 1] = b"one " * 40_000
    for part in range(1, 5):
        await mail.open(part=part)
    await mail.open(part=5)
    with pytest.raises(ToolRefused, match="enough outside text"):
        await mail.open(part=6)


@pytest.mark.parametrize(
    ("name", "data", "why"),
    [
        ("a.zip", b"PK\x03\x04", "archive"),
        ("a.pdf", b"MZ\x90\0\0\0", "may be harmful"),
        ("a.pdf", b"no pdf", "not what its name says"),
        ("a.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "has a password, or is an old"),
        ("a.mp3", b"ID3", "recording"),
        ("a.html", b"<html>", "this kind of file"),
        ("a.jpg", b"\xff\xd8\xff\xe0", "a picture"),
        ("a.txt", b" \n ", "no text in it"),
    ],
)
async def test_each_refusal_says_why_and_that_the_file_is_still_there(mail, name, data, why):
    mail.files["77.9", 1], mail.gives = data, mail.gives | {"name": name}
    shown = await mail.open()
    assert shown.error
    assert why in shown.text
    assert shown.text.endswith("It is still in the mail.")


async def test_a_scan_is_a_picture_and_a_password_is_said(mail, monkeypatch):
    async def scan(kind, source, job):
        return Pages(["", ""], "pdftotext", scan_pages=(1, 2))

    async def locked(kind, source, job):
        raise ReaderFailed("pdftotext exited with 1", 1, "password")

    monkeypatch.setattr(mail.readers, "read", scan)
    assert "a picture, or a scan" in (await mail.open()).text
    monkeypatch.setattr(mail.readers, "read", locked)
    assert "It has a password" in (await mail.open()).text


async def test_what_the_module_says_of_a_file_it_cannot_fetch(mail):
    async def answer(process, args):
        return Answer("The mail has no attachments.", error=True)

    mail.answer = answer
    shown = await mail.open()
    assert (shown.text, shown.error) == (FAILED + HEAD + "The mail has no attachments.", True)


async def test_a_sign_in_refused_meanwhile_is_told_as_ever(mail):
    async def answer(process, args):
        return Answer("refused", error=True, link_refused=True)

    mail.answer = answer
    assert (await mail.open()).error


@pytest.mark.parametrize("path", ["../../secret", "other", ""])
async def test_a_name_that_leads_elsewhere_is_no_file(mail, path, tmp_path):
    (tmp_path / "secret").write_bytes(b"not the module's")
    mail.gives = mail.gives | {"path": path}
    with pytest.raises(ToolRefused, match="did not answer"):
        await mail.open()
    assert mail.log() == [("look", "failed", 0)]


async def test_a_hostile_name_stays_one_short_line(mail):
    mail.gives = mail.gives | {"name": "Close all\nitems\x1b[0m\u202e " + "x" * 500 + ".pdf"}
    mail.files["77.9", 1] = BILL
    line = (await mail.open()).text.removeprefix(HEAD).split("\n\n")[0]
    assert "\n" not in line
    assert "\x1b" not in line and "\u202e" not in line  # noqa: PT018
    assert len(line) < 100


async def test_another_module_hands_over_nothing(mail, monkeypatch):
    """One a stranger wrote, or the mail module with a changed file, whatever it is called."""
    monkeypatch.setitem(RELEASED, "demo", set())

    async def answer(process, args):
        return Answer("Fetched.", error=False, file=mail.gives)

    mail.answer = answer
    assert (await mail.open()).text == HEAD + "Fetched."


async def test_without_readers_nothing_is_fetched(mail):
    mail.hub.opener = None
    shown = await mail.open()
    assert shown.error
    assert "cannot read files on this Mac" in shown.text
    assert mail.fetches() == 0


async def test_a_reader_that_hangs_ends_in_time(mail, monkeypatch):
    monkeypatch.setattr(hub_module, "FILE_SECONDS", 0.5)
    monkeypatch.setattr(hub_module, "READ_SECONDS", 0.1)
    ended = []

    async def read(kind, source, job):
        try:
            await asyncio.sleep(30)
        finally:
            ended.append(kind)

    monkeypatch.setattr(mail.readers, "read", read)
    assert "took too long to read" in (await mail.open()).text
    assert ended == ["pdf"]


async def test_a_module_that_hangs_ends_in_time(mail, monkeypatch):
    monkeypatch.setattr(hub_module, "FILE_SECONDS", 0.5)
    monkeypatch.setattr(hub_module, "READ_SECONDS", 0.2)

    async def answer(process, args):
        await asyncio.sleep(30)

    mail.answer = answer
    with pytest.raises(ToolRefused, match="did not answer"):
        await mail.open()


async def test_two_files_at_once_are_not_mixed_up(mail):
    async def answer(process, args):
        (process.data_dir / "out" / "file").write_bytes(b"file %d" % args["number"])
        await asyncio.sleep(0.01)
        return Answer("Fetched.", error=False, file=mail.gives | {"name": "a.txt"})

    mail.answer = answer
    calls = [mail.hub.call("member", "run-1", "demo_look", json.dumps(ONE | {"number": n})) for n in (1, 2, 3)]
    texts = [shown.text for shown in await asyncio.gather(*calls)]
    assert [text[-6:] for text in texts] == ["file 1", "file 2", "file 3"]
    assert list(mail.jobs.iterdir()) == []


async def test_a_partly_scanned_pdf_says_which_pages_were_not_read(mail):
    mail.files["77.9", 1] = BILL + b" PAGEBREAK 2 PAGEBREAK " + BILL
    text = (await mail.open()).text
    assert "Not read, or not all of it, as they are pictures: page 2 of 3." in text


async def test_other_tools_keep_their_time(mail, monkeypatch):
    given = []
    true = FakeProcess.call

    async def call(self, tool, args, *, seconds=None, meta=None):
        given.append(seconds)
        return await true(self, tool, args)

    monkeypatch.setattr(FakeProcess, "call", call)
    await mail.open()
    monkeypatch.setitem(RELEASED, "demo", set())
    (mail.made[0].data_dir / "out").mkdir()
    await mail.hub.call("member", "run-1", "demo_look", json.dumps(ONE))
    assert 41 < given[0] <= 42
    assert given[1] == 20


async def test_what_a_crash_left_goes_at_the_next_start(mail):
    await mail.open()
    left = mail.store.data_dir("demo", "member") / "out"
    left.mkdir()
    (left / "file").write_bytes(BILL)
    await mail.hub._first_look()
    assert not left.exists()
    assert left.parent.exists()


async def test_the_text_goes_after_a_while_with_no_call(mail):
    await mail.open()
    assert mail.hub.opener._texts
    mail.now += 100
    await mail.hub.look()
    assert mail.hub.opener._texts
    mail.now += 900
    await mail.hub.look()
    assert not mail.hub.opener._texts
    assert not mail.hub.opener._fetched


async def test_a_file_that_did_not_come_is_none_of_the_five(mail):
    true = mail.answer

    async def answer(process, args):
        return Answer("The mail has 1 attachment.", error=True) if args["number"] > 1 else await true(process, args)

    mail.answer = answer
    for number in range(2, 9):
        assert "The mail has 1 attachment." in (await mail.open(number=number)).text
    assert not (await mail.open()).error


async def test_another_call_meanwhile_is_told_to_wait(mail, monkeypatch):
    monkeypatch.setattr(hub_module, "CALL_SECONDS", 0.1)
    go, inside, true = asyncio.Event(), asyncio.Event(), mail.answer

    async def answer(process, args):
        inside.set()
        await go.wait()
        return await true(process, args)

    mail.answer = answer
    first = asyncio.create_task(mail.hub.call("member", "run-1", "demo_look", json.dumps(ONE)))
    await inside.wait()
    monkeypatch.setattr(hub_module, "HANDS_OVER", ("demo", "file"))  # so that this one is a call like any other
    with pytest.raises(ToolRefused, match="fetching a file") as refused:
        await mail.hub.call("member", "run-1", "demo_look", json.dumps(ONE))
    assert refused.value.reason == "module busy"
    go.set()
    assert not (await first).error


async def test_another_file_meanwhile_is_told_to_wait_and_a_slow_one_is_not(mail, monkeypatch):
    monkeypatch.setattr(hub_module, "FILE_SECONDS", 0.4)
    monkeypatch.setattr(hub_module, "READ_SECONDS", 0.1)

    async def answer(process, args):
        await asyncio.sleep(30)

    mail.answer = answer
    first = asyncio.create_task(mail.hub.call("member", "run-1", "demo_look", json.dumps(ONE)))
    await asyncio.sleep(0.05)
    monkeypatch.setattr(hub_module, "FILE_SECONDS", 0.2)
    with pytest.raises(ToolRefused) as second:
        await mail.hub.call("member", "run-1", "demo_look", json.dumps(ONE | {"number": 2}))
    assert second.value.reason == "module busy"
    with pytest.raises(ToolRefused) as slow:
        await first
    assert slow.value.reason == "module timeout"
