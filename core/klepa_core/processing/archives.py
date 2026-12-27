"""An archive's table of contents as text (part c of #137): a ZIP or tar archive, listed, never unpacked.

Core runs this module as a reader of its own, in the sandbox like any other:
`python -I -m klepa_core.processing.archives <input> <output>`. It needs nothing but the standard library.

Only the archive's own index is read: a ZIP's central directory, a tar's headers (a compressed tar is decompressed as a
stream to reach them). No member's bytes are ever read or written, so nothing in the archive can unpack into
gigabytes or land outside the job's folder. Page 1 sums the archive up (what kinds of files, how many, which dates,
which folders); the pages after it list its members, one a line, so that search finds a name inside. The listing stops
after MAX_ENTRIES members and before Core's limit of one original's text.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import os
import sys
import tarfile
import zipfile
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from typing import IO, cast

MAX_ENTRIES = 10_000  # listed
MAX_COUNT = 1_000_000  # counted; past this a tar says "more than"
MAX_ZIP_ENTRIES = 200_000  # zipfile builds an object for every entry before the first is read: refused past this
MAX_ZIP_DIRECTORY = 64 << 20
UNPACK_FACTOR = 20  # a compressed tar may unpack to this times its size, and UNPACK_SLACK more, and no further
UNPACK_SLACK = 1 << 30
LEGACY_NAMES = ("utf-8", "cp866")  # a ZIP name without the UTF-8 flag: macOS writes UTF-8, Windows its DOS page
MAX_OUTPUT_BYTES = 2_000_000  # what Core keeps of one original's text (readers.MAX_TEXT_BYTES)
LINES_PER_PAGE = 200
TOP_FOLDERS = 10
NOT_AN_ARCHIVE = 3  # exit codes
TOO_LARGE = 4
_KINDS = {
    "photo": {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".raw", ".dng"},
    "video": {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".webm"},
    "audio": {".mp3", ".m4a", ".ogg", ".wav", ".aac", ".flac", ".opus"},
    "document": {".pdf", ".doc", ".docx", ".rtf", ".odt", ".txt", ".md", ".xlsx", ".xls", ".ods", ".csv", ".pages"},
}
_PLURAL = {"photo": "photos", "video": "videos", "audio": "audio files", "document": "documents", "other": "others"}


class _Entry:
    __slots__ = ("name", "size", "when")

    def __init__(self, name: str, size: int, when: date | None) -> None:
        self.name, self.size, self.when = name, size, when


def _one_line(name: str) -> str:
    """A member's name as one line of text: no control character, no line or page break of any kind."""
    return "".join(" " if ch in "\t\f\v\x85\u2028\u2029" or ord(ch) < 32 or ord(ch) == 127 else ch for ch in name)


class _TooLarge(Exception):
    pass


def _zip_name(info: zipfile.ZipInfo) -> str:
    """zipfile reads a name without the UTF-8 flag as cp437; read it as macOS or Windows wrote it."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for codec in LEGACY_NAMES:
        try:
            return raw.decode(codec)
        except UnicodeDecodeError:
            continue
    return info.filename


def _zip_bounds(path: str) -> None:
    """The entry count and the directory's size from the end record, before zipfile reads a thing of it."""
    with open(path, "rb") as file:
        end = zipfile._EndRecData(file)  # type: ignore[attr-defined]  # the stdlib's own reader of the end record
    if end is None:
        raise zipfile.BadZipFile("no end record")
    if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_ZIP_ENTRIES or end[zipfile._ECD_SIZE] > MAX_ZIP_DIRECTORY:  # type: ignore[attr-defined]
        raise _TooLarge


def _zip(path: str) -> tuple[str, Iterator[_Entry], bool]:
    _zip_bounds(path)
    archive = zipfile.ZipFile(path)  # closed by the entries it yields
    encrypted = any(info.flag_bits & 1 for info in archive.infolist())

    def entries() -> Iterator[_Entry]:
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                try:
                    when: date | None = date(*info.date_time[:3])
                except ValueError:
                    when = None
                if info.date_time[:3] == (1980, 1, 1):  # DOS's zero: no date was kept
                    when = None
                yield _Entry(_zip_name(info), info.file_size, when)

    return "ZIP", entries(), encrypted


class _Bounded:
    """A decompressed stream that stops at a bound: a tar of zeros cannot hold the reader for long."""

    def __init__(self, raw: IO[bytes], limit: int) -> None:
        self.raw, self.left = raw, limit

    def read(self, size: int = -1) -> bytes:
        data = self.raw.read(size)
        self.left -= len(data)
        if self.left < 0:
            raise _TooLarge
        return data


def _tar(path: str) -> tuple[str, Iterator[_Entry], bool]:
    with open(path, "rb") as probe:
        magic = probe.read(6)
    opener = (
        gzip.open if magic[:2] == b"\x1f\x8b" else
        bz2.open if magic[:3] == b"BZh" else
        lzma.open if magic[:6] == b"\xfd7zXZ\x00" else
        open
    )  # fmt: skip
    raw = cast("IO[bytes]", opener(path, "rb"))
    limit = os.path.getsize(path) * UNPACK_FACTOR + UNPACK_SLACK
    stream = cast("IO[bytes]", _Bounded(raw, limit))
    archive = tarfile.open(fileobj=stream, mode="r|")  # noqa: SIM115 (closed by the entries it yields; a stream)

    def entries() -> Iterator[_Entry]:
        with raw, archive:
            while (info := archive.next()) is not None:
                archive.members.clear()  # type: ignore[attr-defined]  # tarfile keeps every member it saw
                if not info.isfile():
                    continue
                try:  # by the Mac's clock, as a zip keeps it (#1040)
                    when: date | None = datetime.fromtimestamp(info.mtime).date() if info.mtime > 0 else None
                except (OverflowError, ValueError, OSError):
                    when = None
                yield _Entry(info.name, info.size, when)

    return "tar", entries(), False


def _kind(name: str) -> str:
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name.rsplit("/", 1)[-1] else ""
    return next((kind for kind, suffixes in _KINDS.items() if suffix in suffixes), "other")


def _size(n: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return str(n)


def summarise(fmt: str, entries: list[_Entry], total: int, encrypted: bool) -> str:
    kinds = Counter(_kind(entry.name) for entry in entries)
    folders = Counter(entry.name.split("/", 1)[0] for entry in entries if "/" in entry.name)
    dates = sorted(entry.when for entry in entries if entry.when is not None)
    count = f"more than {MAX_COUNT}" if total > MAX_COUNT else str(total)
    lines = [f"{fmt} archive: {count} file{'' if total == 1 else 's'}, {_size(sum(e.size for e in entries))} unpacked"]
    parts = [f"{count} {kind if count == 1 else _PLURAL[kind]}" for kind, count in kinds.most_common()]
    if parts:
        lines.append("Kinds: " + ", ".join(parts))
    if dates:
        lines.append(f"Dates: {dates[0].isoformat()} to {dates[-1].isoformat()}")
    if folders:
        top = ", ".join(f"{_one_line(name)} ({count})" for name, count in folders.most_common(TOP_FOLDERS))
        lines.append(f"Folders: {top}")
    if encrypted:
        lines.append("Its files are encrypted; their names are not.")
    if total > MAX_COUNT:
        lines.append(f"There are more than {MAX_COUNT} files; only the first {len(entries)} are listed.")
    elif total > len(entries):
        lines.append(f"There are {total} files; only the first {len(entries)} are listed.")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    source, target = argv
    try:
        if zipfile.is_zipfile(source):
            fmt, found, encrypted = _zip(source)
        elif tarfile.is_tarfile(source):
            fmt, found, encrypted = _tar(source)
        else:
            return NOT_AN_ARCHIVE
        entries: list[_Entry] = []
        total = 0
        for entry in found:
            total += 1
            if len(entries) < MAX_ENTRIES:
                entries.append(entry)
            if total > MAX_COUNT:
                break
    except _TooLarge:
        return TOO_LARGE
    except (zipfile.BadZipFile, tarfile.TarError, OSError, EOFError, ValueError, lzma.LZMAError):
        return NOT_AN_ARCHIVE
    pages = [summarise(fmt, entries, total, encrypted)]
    lines = [f"{_one_line(e.name)}\t{e.size}\t{e.when.isoformat() if e.when else ''}".rstrip("\t") for e in entries]
    pages += ["\n".join(lines[at : at + LINES_PER_PAGE]) for at in range(0, len(lines), LINES_PER_PAGE)]
    data = "\f".join(pages).encode("utf-8")
    with open(target, "wb") as out:
        out.write(data[: MAX_OUTPUT_BYTES + 1])  # one byte past Core's limit: Core then says it was cut
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
